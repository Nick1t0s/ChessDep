import { createFriendPicker } from './friend-picker.js';
import { api } from './api.js';
import { h, clear } from './dom.js';
import { initLayout } from './layout.js';
import { openModal } from './modal.js';
import { toast } from './toast.js';

const me = await initLayout({ auth: 'required', active: 'play' });

const main = h('main', { class: 'wrap-wide lobby' });

// Режим игры
const MODE_NAMES = {
  dep: 'С депом',
  classic: 'Обычные шахматы',
};

function modeName(m) {
  return MODE_NAMES[m] ?? 'С депом';
}

const modeSelect = h('select', { id: 'game-mode', class: 'game-mode-select', 'aria-label': 'Режим игры' },
  h('option', { value: 'dep' }, 'С депом'),
  h('option', { value: 'classic' }, 'Обычные шахматы'),
);
modeSelect.value = 'dep';

const modeLabel = h('label', { for: 'game-mode', class: 'game-mode-label' }, 'Режим игры');
const modeRow = h('div', { class: 'game-mode-row' }, modeLabel, modeSelect);
const modeCard = h('div', { class: 'card lobby-card mode-card' }, modeRow);

function getSelectedMode() {
  return modeSelect.value === 'classic' ? 'classic' : 'dep';
}

// 1. Активная партия
const goBackActive = h('a', { href: '/index.html', class: 'btn btn-gold btn-block' }, 'Вернуться');
const activeCard = h('div', { class: 'card game-card', hidden: true },
  h('h3', { class: 'card-title' }, 'У вас идёт партия'),
  h('p', { class: 'note' }, 'Вернитесь на доску, чтобы продолжить.'),
  goBackActive,
);

// 2. Играть онлайн
const tcRow = h('div', { class: 'tc-grid online-tc-grid' });
const searchLine = h('div', { class: 'search-state mono' });
const cancelSearch = h('button', { type: 'button', class: 'btn btn-ghost btn-block' }, 'Отмена');
const searchBox = h('div', { class: 'search-box', hidden: true }, searchLine, cancelSearch);
const playCard = h('div', { class: 'card lobby-card' },
  h('h3', { class: 'card-title' }, 'Играть онлайн'),
  tcRow,
  searchBox,
);

// 3. Сыграть с другом
const friendControls = h('div', { class: 'tc-grid friend-tc-grid' });
const friendStates = h('div', { class: 'friend-box' });
const friendCard = h('div', { class: 'card lobby-card friend-card' },
  h('h3', { class: 'card-title' }, 'Сыграть с другом'),
  friendControls,
  friendStates,
);

// 4. Ежедневная награда
const dailyWins = h('p', { class: 'note' }, '');
const dailyBtn = h('button', { type: 'button', class: 'btn btn-gold btn-block' }, 'Забрать');
const dailyNote = h('p', { class: 'note' }, '');
const dailyCard = h('div', { class: 'card lobby-card' },
  h('h3', { class: 'card-title' }, 'Ежедневная награда'),
  dailyWins,
  dailyBtn,
  dailyNote,
);

main.append(activeCard, modeCard, playCard, friendCard, dailyCard);
document.body.appendChild(main);

// ---------- helpers ----------
function showError(e) {
  if (e?.code === 'LOADOUT_INCOMPLETE') {
    toast(e.message + ' — откройте инвентарь', 'error');
    openModal({
      title: 'Неполная экипировка',
      body: h('div', {}, h('p', {}, e.message)),
      actions: [
        { label: 'В инвентарь', kind: 'gold', onClick: () => { location.href = '/inventory.html'; } },
      ],
    });
  } else {
    toast(e.message, 'error');
  }
}

function fmtRemaining(msLeft) {
  if (msLeft <= 0) return 'меньше минуты';
  const totalMin = Math.ceil(msLeft / 60000);
  const hours = Math.floor(totalMin / 60);
  const mins = totalMin % 60;
  if (hours > 0) return String(hours) + ' ч ' + String(mins) + ' мин';
  return String(mins) + ' мин';
}

function fmtElapsed(totalSec) {
  const m = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  return String(m) + ':' + String(sec).padStart(2, '0');
}

// ---------- 1. активная партия ----------
let isRestoringQueue = true;
let isStartingOnline = false;
let isCancellingSearch = false;
let isCreatingInvite = false;
let isCancellingInvite = false;

const onlineTcButtons = [];
const friendTcButtons = [];

let searchTc = '';
let searchMode = 'dep';
let searchStartedAt = 0;
let searchTimer = null;
let searchSeq = 0;
let pollInFlight = false;

let friendPoll = null;
let friendPollInFlight = false;
let inviteCountdown = null;
let activeInviteCode = null;
let activeInviteMode = 'dep';
let activeInviteObj = null;
let activeInviteCountdownEl = null;

function searching() {
  return searchTimer !== null;
}

function updateLobbyControlsState() {
  const hasActiveGame = Boolean(activeGame?.game_id);
  const isOnlineBusy = searching() || isStartingOnline || isCancellingSearch || isRestoringQueue;
  const isFriendBusy = (activeInviteCode !== null) || isCreatingInvite || isCancellingInvite || isRestoringQueue;
  const isBusy = hasActiveGame || isOnlineBusy || isFriendBusy || isRestoringQueue;

  modeSelect.disabled = isBusy;
  modeCard.hidden = hasActiveGame;

  tcRow.hidden = hasActiveGame || searching() || isCancellingSearch;
  for (const btn of onlineTcButtons) {
    btn.disabled = isBusy;
  }

  friendControls.hidden = hasActiveGame || (activeInviteCode !== null);
  for (const btn of friendTcButtons) {
    btn.disabled = isBusy;
  }
}

let activeGame = null;
updateLobbyControlsState();

activeGame = await api('GET', '/me/active-game').catch(() => null);
if (activeGame?.game_id) {
  isRestoringQueue = false;
  goBackActive.setAttribute('href', '/game.html?id=' + encodeURIComponent(activeGame.game_id));
  activeCard.hidden = false;
  modeCard.hidden = true;
  tcRow.hidden = true;
  friendControls.hidden = true;
  updateLobbyControlsState();
} else {
  initLobbyPlay();
}

// ---------- 2. играть онлайн ----------
function stopSearch(pollCancelToast) {
  searchSeq += 1;
  if (searchTimer !== null) {
    clearInterval(searchTimer);
    searchTimer = null;
  }
  searchBox.hidden = true;
  updateLobbyControlsState();
  if (pollCancelToast) toast('Поиск отменён', 'info');
}

async function leaveQueue() {
  try {
    await fetch('/api/v1/matchmaking/queue', {
      method: 'DELETE',
      credentials: 'same-origin',
      keepalive: true,
    });
  } catch {
    /* страница закрывается */
  }
}

function enterSearch(tc, mode = null) {
  if (searchTimer !== null) return;
  const mySeq = ++searchSeq;
  searchTc = tc;
  searchMode = mode || getSelectedMode();
  searchStartedAt = Date.now();
  searchBox.hidden = false;
  updateLobbyControlsState();

  const updateSearchLine = () => {
    clear(searchLine);
    searchLine.append(
      'Ищем соперника · ' + modeName(searchMode) + ' · ' + searchTc + ' · ' + fmtElapsed(Math.floor((Date.now() - searchStartedAt) / 1000)),
    );
  };
  updateSearchLine();

  searchTimer = setInterval(async () => {
    updateSearchLine();
    if (pollInFlight) return;
    pollInFlight = true;
    try {
      const status = await api('GET', '/matchmaking/status');
      if (mySeq !== searchSeq || searchTimer === null) return;
      if (status.status === 'matched' && status.game_id) {
        stopSearch(false);
        location.href = '/game.html?id=' + encodeURIComponent(status.game_id);
      } else if (status.status === 'idle') {
        stopSearch(true);
      } else if (status.status === 'queued') {
        if (status.mode && status.mode !== searchMode) {
          searchMode = status.mode;
          modeSelect.value = status.mode;
        }
      }
    } catch {
      /* сеть моргнула — продолжим на следующем тике */
    } finally {
      pollInFlight = false;
    }
  }, 1000);
}

cancelSearch.addEventListener('click', async () => {
  if (isCancellingSearch || !searching()) return;
  isCancellingSearch = true;
  cancelSearch.disabled = true;
  searchSeq += 1;
  if (searchTimer !== null) {
    clearInterval(searchTimer);
    searchTimer = null;
  }
  updateLobbyControlsState();
  try {
    await api('DELETE', '/matchmaking/queue');
    try {
      const active = await api('GET', '/me/active-game');
      if (active?.game_id) {
        stopSearch(false);
        location.href = '/game.html?id=' + encodeURIComponent(active.game_id);
        return;
      }
    } catch {
      /* сетевая ошибка не должна ломать отмену */
    }
    stopSearch(false);
    toast('Поиск отменён', 'info');
  } catch (e) {
    toast(e.message || 'Ошибка отмены поиска', 'error');
    if (searchTimer === null && !searchBox.hidden) enterSearch(searchTc, searchMode);
  } finally {
    isCancellingSearch = false;
    cancelSearch.disabled = false;
    updateLobbyControlsState();
  }
});

function onPageHide() {
  if (searching()) leaveQueue();
  stopFriendTimers();
}

async function onPageShow(event) {
  if (!event || !event.persisted) return;
  try {
    const freshActive = await api('GET', '/me/active-game');
    activeGame = freshActive;
    if (freshActive?.game_id) {
      stopSearch(false);
      stopFriendTimers();
      goBackActive.setAttribute('href', '/game.html?id=' + encodeURIComponent(freshActive.game_id));
      activeCard.hidden = false;
      modeCard.hidden = true;
      tcRow.hidden = true;
      friendControls.hidden = true;
      updateLobbyControlsState();
      return;
    }
    activeCard.hidden = true;
    modeCard.hidden = false;
    updateLobbyControlsState();
    if (onlineTcButtons.length === 0 && !isRestoringQueue) {
      isRestoringQueue = true;
      updateLobbyControlsState();
      await initLobbyPlay();
    }
  } catch {
    /* сохраняем текущее отображение при сетевой ошибке */
  }

  // Если были в поиске — не возвращаем автоматически, синхронизируем с сервером.
  if (searching()) {
    try {
      const status = await api('GET', '/matchmaking/status');
      if (status.status === 'matched' && status.game_id) {
        stopSearch(false);
        location.href = '/game.html?id=' + encodeURIComponent(status.game_id);
        return;
      }
      if (status.status !== 'queued') {
        stopSearch(false);
      }
    } catch {
      stopSearch(false);
    }
  }

  // Восстановление таймера и опроса действующего приглашения (не создавая новое).
  if (activeInviteCode !== null && activeInviteObj !== null) {
    const expires = Date.parse(activeInviteObj.expires_at);
    if (!Number.isFinite(expires) || expires <= Date.now()) {
      renderFriendIdle('Приглашение истекло');
    } else {
      startFriendInviteTimers(activeInviteObj);
    }
  }
  updateLobbyControlsState();
}

window.addEventListener('pagehide', onPageHide);
window.addEventListener('pageshow', onPageShow);

function initOnlineControls(config) {
  for (const tc of config.time_controls ?? []) {
    const btn = h('button', { type: 'button', class: 'btn btn-ghost btn-tc' }, tc);
    btn.addEventListener('click', async () => {
      if (isRestoringQueue || isStartingOnline || searching() || isCreatingInvite || activeInviteCode !== null || isCancellingSearch || isCancellingInvite) {
        return;
      }
      isStartingOnline = true;
      updateLobbyControlsState();
      const chosenMode = getSelectedMode();
      try {
        await api('POST', '/matchmaking/queue', { time_control: tc, mode: chosenMode });
        enterSearch(tc, chosenMode);
      } catch (e) {
        if (e.code === 'ALREADY_IN_GAME') {
          try {
            const active = await api('GET', '/me/active-game');
            if (active?.game_id) {
              location.href = '/game.html?id=' + encodeURIComponent(active.game_id);
              return;
            }
            toast('У вас уже есть активная партия, но её не удалось найти. Обновите страницу.', 'info');
          } catch (activeErr) {
            showError(activeErr);
          }
        } else {
          showError(e);
        }
      } finally {
        isStartingOnline = false;
        updateLobbyControlsState();
      }
    });
    onlineTcButtons.push(btn);
    tcRow.appendChild(btn);
  }
}

function initFriendControls(config) {
  for (const tc of config.time_controls ?? []) {
    const btn = h('button', { type: 'button', class: 'btn btn-ghost btn-tc friend-tc-btn' }, tc);
    btn.addEventListener('click', async () => {
      if (isRestoringQueue || isCreatingInvite || activeInviteCode !== null || searching() || isStartingOnline || isCancellingSearch || isCancellingInvite) {
        return;
      }
      isCreatingInvite = true;
      updateLobbyControlsState();
      const chosenMode = getSelectedMode();
      try {
        const invite = await api('POST', '/invites', { time_control: tc, mode: chosenMode });
        renderFriendInvite(invite);
      } catch (e) {
        if (e.code === 'ALREADY_IN_GAME') {
          try {
            const active = await api('GET', '/me/active-game');
            if (active?.game_id) {
              location.href = '/game.html?id=' + encodeURIComponent(active.game_id);
              return;
            }
            toast('У вас уже есть активная партия, но её не удалось найти. Обновите страницу.', 'info');
          } catch (activeErr) {
            showError(activeErr);
          }
        } else {
          showError(e);
        }
      } finally {
        isCreatingInvite = false;
        updateLobbyControlsState();
      }
    });
    friendTcButtons.push(btn);
    friendControls.appendChild(btn);
  }
}

async function initLobbyPlay() {
  try {
    const config = await api('GET', '/config');
    initOnlineControls(config);
    initFriendControls(config);
    updateLobbyControlsState();

    try {
      const status = await api('GET', '/matchmaking/status');
      if (status.status === 'queued') {
        const mode = status.mode || 'dep';
        modeSelect.value = mode;
        enterSearch(status.time_control, mode);
      } else if (status.status === 'matched' && status.game_id) {
        location.href = '/game.html?id=' + encodeURIComponent(status.game_id);
      }
    } catch {
      /* просто не показываем поиск */
    }
  } catch (e) {
    showError(e);
  } finally {
    isRestoringQueue = false;
    updateLobbyControlsState();
  }
}

// ---------- 3. сыграть с другом ----------
function stopFriendTimers() {
  if (friendPoll !== null) {
    clearInterval(friendPoll);
    friendPoll = null;
  }
  friendPollInFlight = false;
  if (inviteCountdown !== null) {
    clearInterval(inviteCountdown);
    inviteCountdown = null;
  }
}

function renderFriendIdle(message) {
  activeInviteCode = null;
  activeInviteMode = 'dep';
  activeInviteObj = null;
  activeInviteCountdownEl = null;
  stopFriendTimers();
  clear(friendStates);
  updateLobbyControlsState();
  if (message) friendStates.append(h('p', { class: 'note' }, message));
}

function startFriendInviteTimers(invite) {
  stopFriendTimers();
  const currentCode = invite.code;
  const countdown = activeInviteCountdownEl;
  friendPoll = setInterval(async () => {
    if (activeInviteCode !== currentCode || friendPollInFlight || document.visibilityState !== 'visible') return;
    friendPollInFlight = true;
    try {
      const active = await api('GET', '/me/active-game');
      if (activeInviteCode !== currentCode) return;
      if (active?.game_id) {
        stopFriendTimers();
        location.href = '/game.html?id=' + encodeURIComponent(active.game_id);
      }
    } catch {
      /* продолжаем поллинг */
    } finally {
      friendPollInFlight = false;
    }
  }, 2000);

  const expires = Date.parse(invite.expires_at);
  if (countdown) countdown.textContent = 'истекает через ' + fmtRemaining(expires - Date.now());
  inviteCountdown = setInterval(() => {
    const left = expires - Date.now();
    if (left <= 0) {
      renderFriendIdle('Приглашение истекло');
      return;
    }
    if (countdown) countdown.textContent = 'истекает через ' + fmtRemaining(left);
  }, 1000);
}

function renderFriendInvite(invite) {
  stopFriendTimers();
  clear(friendStates);

  const currentCode = invite.code;
  activeInviteCode = currentCode;
  activeInviteMode = invite.mode || getSelectedMode();
  activeInviteObj = invite;
  updateLobbyControlsState();

  const preselectedFriendId = new URLSearchParams(location.search).get('friend');

  const link = location.origin + '/invite.html?code=' + encodeURIComponent(invite.code);
  const field = h('input', { class: 'invite-link mono', readonly: 'true', 'aria-label': 'Ссылка-приглашение', value: link });
  const copy = h('button', { type: 'button', class: 'btn btn-ghost' }, 'Копировать');
  const countdown = h('span', { class: 'mono invite-countdown' }, '');
  const cancel = h('button', { type: 'button', class: 'btn btn-ghost' }, 'Отменить');

  const currentModeTitle = modeName(activeInviteMode);
  const inviteHeader = h('div', { class: 'invite-mode-info' },
    h('span', { class: 'invite-mode-badge' }, currentModeTitle),
    invite.time_control ? h('span', { class: 'mono note' }, ' · ' + invite.time_control) : null,
  );

  copy.addEventListener('click', async () => {
    if (navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(link);
        toast('Скопировано', 'success');
        return;
      } catch {
        /* clipboard недоступен */
      }
    }
    field.focus();
    field.select();
    toast('Скопируйте ссылку вручную', 'info');
  });

  cancel.addEventListener('click', async () => {
    if (isCancellingInvite || activeInviteCode !== currentCode) return;
    isCancellingInvite = true;
    cancel.disabled = true;
    updateLobbyControlsState();
    try {
      await api('DELETE', '/invites/' + encodeURIComponent(currentCode));
      if (activeInviteCode === currentCode) {
        renderFriendIdle();
        toast('Приглашение отменено', 'info');
      }
    } catch (e) {
      if (activeInviteCode === currentCode) {
        toast(e.message || 'Ошибка отмены приглашения', 'error');
      }
    } finally {
      isCancellingInvite = false;
      if (activeInviteCode === currentCode) {
        cancel.disabled = false;
      }
      updateLobbyControlsState();
    }
  });

  activeInviteCountdownEl = countdown;
  startFriendInviteTimers(invite);

  // Quick friend invite section
  const sentFriendIds = new Set();
  let isSending = false;
  let selectedFriend = null;

  const sendBtn = h('button', {
    type: 'button',
    class: 'btn btn-gold btn-send-invite',
    disabled: 'true',
  }, 'Отправить приглашение');

  const sendStatus = h('div', {
    class: 'friend-send-status note',
    'aria-live': 'polite',
  });

  function updateSendBtn() {
    if (!selectedFriend) {
      sendBtn.disabled = true;
      sendBtn.textContent = 'Отправить приглашение';
    } else if (sentFriendIds.has(selectedFriend.id)) {
      sendBtn.disabled = true;
      sendBtn.textContent = 'Приглашение отправлено ' + selectedFriend.login;
    } else {
      sendBtn.disabled = isSending;
      sendBtn.textContent = 'Отправить ' + selectedFriend.login;
    }
  }

  sendBtn.addEventListener('click', async () => {
    if (!selectedFriend || isSending || sentFriendIds.has(selectedFriend.id)) return;
    if (activeInviteCode !== currentCode) return;

    const targetFriend = selectedFriend;
    isSending = true;
    updateSendBtn();
    clear(sendStatus);

    try {
      if (activeInviteCode !== currentCode) return;
      await api('POST', `/invites/${encodeURIComponent(currentCode)}/send`, {
        friend_id: targetFriend.id,
      });

      if (activeInviteCode !== currentCode) return;

      sentFriendIds.add(targetFriend.id);
      toast('Приглашение отправлено ' + targetFriend.login, 'success');
      sendStatus.append(h('span', { class: 'text-success' }, 'Приглашение успешно отправлено игроку ' + targetFriend.login));
    } catch (e) {
      if (activeInviteCode !== currentCode) return;
      const msg = e.message || 'Ошибка отправки приглашения';
      toast(msg, 'error');
      sendStatus.append(h('span', { class: 'text-error' }, msg));
    } finally {
      if (activeInviteCode === currentCode) {
        isSending = false;
        updateSendBtn();
      }
    }
  });

  const picker = createFriendPicker({
    searchAll: false,
    selectedId: preselectedFriendId,
    onSelect: (user) => {
      selectedFriend = user;
      updateSendBtn();
      clear(sendStatus);
    },
  });

  const quickInviteBox = h('div', { class: 'lobby-friend-invite' },
    h('h4', { class: 'section-title' }, 'Быстрое приглашение друга (' + currentModeTitle + ')'),
    picker,
    h('div', { class: 'friend-send-row' }, sendBtn),
    sendStatus,
  );

  friendStates.append(
    inviteHeader,
    quickInviteBox,
    h('p', { class: 'note' }, 'Или отправьте другу публичную ссылку (' + currentModeTitle + '):'),
    h('div', { class: 'invite-row' }, field, copy),
    h('div', { class: 'invite-meta' }, countdown, cancel),
  );
}

// ---------- 4. ежедневная награда ----------
function renderDaily(reward) {
  const status = reward ?? { wins_today: 0, wins_required: 0, claimed_today: false, available: false };
  clear(dailyWins);
  dailyWins.append('Побед сегодня: ' + status.wins_today + ' / ' + status.wins_required);
  dailyBtn.disabled = !status.available;
  clear(dailyNote);
  if (status.claimed_today) {
    dailyNote.append('Награда за сегодня получена');
  } else if (!status.available) {
    dailyNote.append('Победите ещё в ' + (status.wins_required - status.wins_today) + ' партиях');
  }
}

async function loadDaily() {
  try {
    renderDaily(await api('GET', '/me/daily-reward'));
  } catch (e) {
    toast(e.message, 'error');
  }
}

dailyBtn.addEventListener('click', async () => {
  dailyBtn.disabled = true;
  try {
    const out = await api('POST', '/me/daily-reward');
    openModal({
      title: 'Награда получена',
      body: h('div', {}, h('p', {}, 'Вам выпал кейс «' + out.case.name + '»')),
      actions: [
        { label: 'Позже', kind: 'ghost' },
        { label: 'Открыть', kind: 'gold', onClick: () => { location.href = '/case.html?item=' + encodeURIComponent(out.item.id); } },
      ],
    });
  } catch (e) {
    toast(e.message, 'error');
  } finally {
    await loadDaily();
  }
});

loadDaily();
