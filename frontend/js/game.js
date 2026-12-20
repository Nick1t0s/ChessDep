import { api } from './api.js';
import { h, clear } from './dom.js';
import { initLayout, setBalance } from './layout.js';
import { createBoard } from './board.js';
import { connectGame } from './ws.js';
import { playDep } from './dep-fx.js';
import { playSound } from './sound.js';
import { fmtClock, END_REASON_RU, PIECE_NAME_RU, DEP_REASON_RU } from './format.js';
import { glyph, pieceNode } from './pieces.js';
import { toast } from './toast.js';
import { openModal, confirmModal } from './modal.js';
import { createMoveList } from './game-moves.js';
import { createChat } from './game-chat.js';
import { createUserSocialControls } from './social-controls.js';
import { pollNotifications } from './notification-center.js';
import { commitNotificationAction } from './notification-state.js';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

await main();

async function main() {
  await initLayout({ auth: 'required', active: 'play' });

  const params = new URLSearchParams(location.search);
  const id = params.get('id') ?? '';
  if (!UUID_RE.test(id)) {
    const bad = h('main', { class: 'game-main' },
      h('div', { class: 'card center-note' },
        h('p', {}, 'Некорректная ссылка на партию.'),
        h('a', { href: '/index.html', class: 'btn btn-gold' }, 'В лобби'),
      ),
    );
    document.body.appendChild(bad);
    return;
  }

  // ---- переменные партии ----
  let state = null;          // последнее применённое GameState
  let mode = 'idle';         // idle | dep_piece | dep_target
  let selected = null;       // выбранная клетка
  let depOptions = null;
  let depPiece = null;
  let depTarget = null;
  let busy = false;          // собственный запрос в полёте
  let fxPending = 0;         // счётчик активных/ожидающих анимаций депа
  let endShown = false;
  let endTimer = null;
  let gameOverInfo = null;
  let endBody = null;        // тело открытой модалки итога
  let endInfoFilled = false; // Elo и награда уже дописаны
  let receivedAt = 0;
  let pauseRemainMs = 0;
  let forbidden = false;
  let firstStateSeen = false;
  let viewing = null;        // просматриваемое событие (история ходов) или null
  let eventsChain = Promise.resolve();
  let activeActionModal = null; // { kind: 'promo' | 'resign', version, stale, close }
  const STALE_POS_MSG = 'Позиция изменилась. Повторите действие';

  let rematchPollTimer = null;
  let rematchInFlight = false;
  let rematchDone = false;
  let rematchExpiresAt = 0;
  let pollInFlight = false;
  let rematchBtnRef = null;
  let rematchMsgRef = null;
  let incomingRematchBox = null;
  let incomingRematchInvite = null;
  let incomingRematchBusy = false;
  let incomingRematchInFlight = false;
  let incomingRematchRefreshQueued = false;
  let incomingRematchExpiryTimer = null;
  let incomingRematchSyncBound = false;
  let incomingRematchRenderedKey = null;
  let incomingRematchExpiryCheckedKey = null;
  let incomingRematchEpoch = 0;
  let clockTimer = null;
  let conn = null;
  let wsOpenedOnce = false;
  let restoring = false;
  let restoreSeq = 0;

  window.addEventListener('pagehide', cleanupPage);
  window.addEventListener('pageshow', onPageShow);
  window.addEventListener('beforeunload', cleanupRematch);

  function clearIncomingRematchExpiry() {
    if (incomingRematchExpiryTimer !== null) {
      clearTimeout(incomingRematchExpiryTimer);
      incomingRematchExpiryTimer = null;
    }
  }

  function unbindIncomingRematchSync() {
    if (!incomingRematchSyncBound) return;
    incomingRematchSyncBound = false;
    window.removeEventListener('chessdep:notifications-polled', onIncomingRematchEvent);
    window.removeEventListener('chessdep:notifications-updated', onIncomingRematchEvent);
  }

  function bindIncomingRematchSync() {
    if (incomingRematchSyncBound) return;
    incomingRematchSyncBound = true;
    window.addEventListener('chessdep:notifications-polled', onIncomingRematchEvent);
    window.addEventListener('chessdep:notifications-updated', onIncomingRematchEvent);
  }

  function onIncomingRematchEvent() {
    if (!endShown || state === null || state.status !== 'finished' || isSpectator()) return;
    refreshIncomingRematch();
  }

  function cleanupRematch() {
    if (rematchPollTimer !== null) {
      clearInterval(rematchPollTimer);
      rematchPollTimer = null;
    }
    clearIncomingRematchExpiry();
    pollInFlight = false;
  }

  function cleanupPage() {
    restoreSeq += 1;
    incomingRematchEpoch += 1;
    cleanupRematch();
    unbindIncomingRematchSync();
    if (clockTimer !== null) {
      clearInterval(clockTimer);
      clockTimer = null;
    }
    if (conn !== null) {
      conn.close();
      conn = null;
    }
  }

  function ensureClockTimer() {
    if (clockTimer === null) {
      clockTimer = setInterval(() => clockTick(), 100);
    }
  }

  function ensureConnection() {
    if (conn !== null) return;
    const myConn = connectGame(id, {
      onMessage: (msg) => {
        if (conn !== myConn) return;
        onMessage(msg);
      },
      onStatus: (status) => {
        if (conn !== myConn) return;
        onStatus(status);
      },
    });
    conn = myConn;
  }

  async function onPageShow(event) {
    if (!event || !event.persisted) return;
    const mySeq = ++restoreSeq;
    restoring = true;
    updateButtons();
    boardRender();
    ensureClockTimer();

    try {
      const fresh = await api('GET', '/games/' + id);
      if (mySeq !== restoreSeq) return;
      const nowMs = performance.now();
      const prevVersion = state?.version ?? null;
      restoring = false;
      applyState(fresh, nowMs);
      if (prevVersion !== null && fresh.version === prevVersion) {
        updateButtons();
        boardRender();
        if (fresh.status !== 'active' && !endShown) scheduleEnd();
      }
      ensureConnection();
      if (endShown && fresh.status === 'finished' && !isSpectator()) {
        bindIncomingRematchSync();
        refreshIncomingRematch();
        if (rematchDone && !rematchInFlight && rematchPollTimer === null && rematchMsgRef) {
          if (rematchExpiresAt > 0 && Date.now() > rematchExpiresAt) {
            rematchDone = false;
            rematchInFlight = false;
            if (rematchBtnRef) rematchBtnRef.disabled = false;
            rematchMsgRef.hidden = false;
            rematchMsgRef.textContent = 'Время ожидания реванша истекло';
          } else {
            startRematchPoll(rematchMsgRef, rematchBtnRef);
          }
        }
      }
    } catch (e) {
      if (mySeq !== restoreSeq) return;
      if (e && (e.status === 401 || e.status === 403 || e.status === 404)) {
        forbidden = true;
        restoring = false;
        updateButtons();
        boardRender();
      } else {
        // Держим restoring=true до получения актуального state по WS.
        ensureConnection();
      }
    }
  }

  // ---- очередь событий: всё последовательно ----
  let chain = Promise.resolve();
  function enqueue(fn) {
    chain = chain.then(fn).catch((e) => console.error(e));
    return chain;
  }

  // ---- DOM ----
  const oppPanel = playerPanel();
  const youPanel = playerPanel();
  const cancelPick = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Отмена');
  cancelPick.addEventListener('click', () => cancelDep());
  const depHint = h('div', { class: 'dep-hint' }, h('span', { class: 'dep-hint-text' }, 'Выберите фигуру для депа'), cancelPick);
  depHint.hidden = true;

  const spectatorBadge = h('div', { class: 'spectator-badge', hidden: true }, 'Вы смотрите партию');
  const gameModeBadge = h('div', { class: 'game-mode-badge', id: 'game-mode-badge' }, 'С депом');

  const viewBannerText = h('span', { class: 'view-banner-text' });
  const viewBannerBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'К текущей позиции');
  viewBannerBtn.addEventListener('click', () => exitView());
  const viewBanner = h('div', { class: 'view-banner', hidden: true }, viewBannerText, viewBannerBtn);

  const checkBannerTitle = h('span', { class: 'check-banner-title' }, 'Вам шах');
  const checkBannerHint = h('span', { class: 'check-banner-hint' }, 'Король под боем — защитите его или отступите');
  const checkBanner = h('div', {
    class: 'check-banner',
    role: 'status',
    'aria-live': 'polite',
    hidden: true,
  }, checkBannerTitle, checkBannerHint);

  const boardBox = h('div', { class: 'board-box' });
  const boardApi = createBoard(boardBox, {
    onSquareClick,
    canDrag,
    onDragStart,
    onPieceDrop,
  });

  const drawBannerTitle = h('span', { class: 'banner-text' }, 'Соперник предлагает ничью');
  const drawAccept = h('button', { type: 'button', class: 'btn btn-gold btn-sm' }, 'Принять');
  const drawDecline = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Отклонить');
  drawAccept.addEventListener('click', () => gameAction('/draw/accept'));
  drawDecline.addEventListener('click', () => gameAction('/draw/decline'));
  const drawBanner = h('div', { class: 'card banner' }, drawBannerTitle, drawAccept, drawDecline);
  drawBanner.hidden = true;

  const depPanel = h('div', { class: 'card dep-panel', hidden: true });
  const connIndicator = h('div', { class: 'conn card', hidden: true }, 'Соединение потеряно, переподключаемся…');

  const depCountEl = h('span', { class: 'btn-cap' });
  const btnDep = h('button', { type: 'button', class: 'btn btn-gold btn-block' }, 'Деп', depCountEl);
  btnDep.addEventListener('click', () => onDepClick());
  const btnDraw = h('button', { type: 'button', class: 'btn btn-ghost btn-block' }, 'Предложить ничью');
  btnDraw.addEventListener('click', () => {
    if (!state || state.draw_offer_by !== null) return;
    gameAction('/draw/offer');
  });
  const btnResign = h('button', { type: 'button', class: 'btn btn-danger btn-block' }, 'Сдаться');
  btnResign.addEventListener('click', onResign);

  const movesBox = h('div', { class: 'moves' });
  const movesCard = h('div', { class: 'card moves-card' }, h('h4', { class: 'card-title' }, 'Ходы'), movesBox);

  const chatBox = h('div', { class: 'chat-box' });
  const chatCard = h('div', { class: 'card chat-card' }, h('h4', { class: 'card-title' }, 'Чат'), chatBox);

  const actionsCard = h('div', { class: 'card actions-card' }, btnDep, btnDraw, btnResign);

  const sideCol = h('div', { class: 'side-col' }, connIndicator, drawBanner, depPanel, actionsCard, movesCard, chatCard);

  const gameMain = h('main', { class: 'game-main' },
    h('div', { class: 'match-grid' },
      h('div', { class: 'board-side' }, spectatorBadge, viewBanner, gameModeBadge, oppPanel, checkBanner, depHint, boardBox, youPanel),
      sideCol,
    ),
  );
  document.body.appendChild(gameMain);

  const moves = createMoveList(movesBox, { onSelect: viewEvent });
  const chat = createChat(chatBox, { gameId: id, canWrite: true });

  function isClassicGame() {
    return (state?.mode ?? 'dep') === 'classic';
  }

  function playerPanel() {
    return h('div', { class: 'player-panel' },
      h('span', { class: 'p-king' }, ''),
      h('b', { class: 'p-login' }, '—'),
      h('span', { class: 'p-elo' }, ''),
      h('span', { class: 'p-deps' }, ''),
      h('span', { class: 'p-clock' }, '—'),
    );
  }

  // ---- состояние ----
  function isSpectator() {
    return state !== null && state.you === 'spectator';
  }

  function isOwnKingInCheck() {
    if (state === null || state.status !== 'active') return false;
    if (isSpectator() || viewing !== null) return false;
    if (!state.check_square) return false;
    if (state.turn !== state.you) return false;
    const cell = pieceAt(state.check_square);
    return cell !== null && cell.piece === 'K' && cell.color === state.you;
  }

  function updateCheckBanner() {
    checkBanner.hidden = !isOwnKingInCheck();
  }

  function applyState(s, receivedAtMs = performance.now()) {
    if (s === null || typeof s !== 'object') return;
    if (state !== null && s.version < state.version) return; // защита от перепутанного порядка
    if (state !== null && s.version === state.version) {
      const nextServerTime = s.clocks?.server_time_ms;
      const curServerTime = state.clocks?.server_time_ms;
      if (
        typeof nextServerTime !== 'number'
        || (typeof curServerTime === 'number' && nextServerTime < curServerTime)
      ) {
        if (restoring) {
          restoring = false;
          updateButtons();
          boardRender();
        }
        return;
      }
      state = { ...state, clocks: s.clocks };
      receivedAt = receivedAtMs;
      pauseRemainMs = Math.max(0, (s.clocks?.paused_until_ms ?? 0) - (s.clocks?.server_time_ms ?? 0));
      if (restoring) {
        restoring = false;
        updateButtons();
        boardRender();
      }
      clockTick();
      return;
    }
    const prevState = state;
    state = s;
    restoring = false;
    receivedAt = receivedAtMs;
    pauseRemainMs = Math.max(0, (s.clocks?.paused_until_ms ?? 0) - (s.clocks?.server_time_ms ?? 0));
    const spectator = isSpectator();
    const versionGrew = prevState !== null;
    // Звук хода: ply растёт только от ходов (деп, ничья, чат его не меняют).
    if (prevState !== null && state.ply > prevState.ply && state.last_action?.kind === 'move') {
      playSound(state.last_action.san?.includes('x') ? 'capture' : 'move');
    }

    // Игрок, чей сейчас ход, всегда смотрит актуальную позицию; завершённую партию показываем сразу.
    if (viewing !== null && versionGrew && (state.status !== 'active' || (!spectator && state.turn === state.you))) exitView();

    const isClassic = isClassicGame();
    gameModeBadge.textContent = isClassic ? 'Обычные шахматы' : 'С депом';
    gameModeBadge.setAttribute('data-mode', isClassic ? 'classic' : 'dep');
    gameMain.classList.toggle('game-classic', isClassic);

    boardApi.setOrientation(state.you === 'black' ? 'black' : 'white');
    if (versionGrew && activeActionModal !== null && state.version !== activeActionModal.version) {
      const staleModal = activeActionModal;
      activeActionModal = null;
      staleModal.stale = true;
      if (typeof staleModal.close === 'function') staleModal.close();
      toast(STALE_POS_MSG, 'info');
    }
    if (mode !== 'idle' && (versionGrew || isClassic || spectator || state.status !== 'active' || state.turn !== state.you)) {
      mode = 'idle';
      depOptions = null;
      depPiece = null;
      depTarget = null;
      depHint.hidden = true;
      renderDepPanel();
    }
    if (mode === 'idle') selected = null;
    boardRender();
    renderPanels();
    updateButtons();
    updateCheckBanner();
    spectatorBadge.hidden = !spectator;
    actionsCard.hidden = spectator;
    depHint.hidden = isClassic || spectator || mode !== 'dep_piece';
    depPanel.hidden = isClassic || spectator || mode === 'idle';
    drawBanner.hidden = spectator
      || !(state.draw_offer_by !== null && state.draw_offer_by !== state.you && state.status === 'active');

    if (spectator) {
      if (state.status !== 'active' && !endShown) scheduleEnd();
      else if (state.status === 'active') clearEndTimer();
    } else if (state.status !== 'active' && !endShown) scheduleEnd();
    else if (state.status === 'active') clearEndTimer();

    // История ходов: первичная полная загрузка, затем инкрементально по версии.
    if (!firstStateSeen) {
      firstStateSeen = true;
      loadEvents(false);
    } else if (versionGrew) {
      loadEvents(true);
    }
  }

  function scheduleEnd() {
    if (endTimer !== null || endShown) return;
    endTimer = setTimeout(() => {
      endTimer = null;
      showEnd(null);
    }, 350);
  }

  function clearEndTimer() {
    if (endTimer !== null) {
      clearTimeout(endTimer);
      endTimer = null;
    }
  }

  async function rememberGameOver(data) {
    let meFresh = null;
    try {
      meFresh = await api('GET', '/me', undefined, { redirectOn401: false });
    } catch {
      meFresh = null;
    }
    if (meFresh) setBalance(meFresh.balance);
    gameOverInfo = {
      result: data?.result ?? null,
      end_reason: data?.end_reason ?? null,
      eloDelta: data?.elo_delta ? data.elo_delta[state.you] : null,
      reward: data?.rewards ? data.rewards[state.you] : null,
      myElo: meFresh ? meFresh.elo : null,
    };
    if (endShown) fillEndInfo(gameOverInfo);
    else showEnd(gameOverInfo);
  }

  function fillEndInfo(info) {
    if (endBody === null || info === null || endInfoFilled) return;
    endInfoFilled = true;
    if (info.eloDelta !== null && info.eloDelta !== undefined && info.myElo !== null) {
      const delta = info.eloDelta;
      const sign = delta > 0 ? '+' : '';
      endBody.appendChild(h('p', { class: 'm-line' }, 'Elo ' + info.myElo + ' (' + sign + delta + ')'));
    }
    if (info.reward !== null && info.reward > 0) {
      endBody.appendChild(h('p', { class: 'm-line' }, 'Награда +' + info.reward + ' ◈'));
    }
  }

  function onRematchClick(msgEl, btnEl) {
    if (rematchInFlight || rematchDone) return false;
    rematchInFlight = true;
    if (btnEl) btnEl.disabled = true;
    msgEl.hidden = false;
    msgEl.textContent = 'Отправка вызова...';

    api('POST', '/games/' + id + '/rematch')
      .then((res) => {
        rematchDone = true;
        rematchInFlight = false;
        if (res && res.expires_at) {
          rematchExpiresAt = new Date(res.expires_at).getTime();
        } else {
          rematchExpiresAt = Date.now() + 60000;
        }
        msgEl.textContent = 'Ожидание соперника...';
        startRematchPoll(msgEl, btnEl);
      })
      .catch((e) => {
        rematchInFlight = false;
        rematchDone = false;
        if (btnEl) btnEl.disabled = false;
        msgEl.textContent = e.message || 'Ошибка отправки вызова';
        toast(e.message || 'Ошибка реванша', 'error');
      });

    return false;
  }

  function startRematchPoll(msgEl, btnEl) {
    if (rematchPollTimer !== null) return;
    rematchPollTimer = setInterval(async () => {
      if (pollInFlight || document.hidden) return;
      if (rematchExpiresAt > 0 && Date.now() > rematchExpiresAt) {
        cleanupRematch();
        rematchDone = false;
        rematchInFlight = false;
        if (btnEl) btnEl.disabled = false;
        msgEl.textContent = 'Время ожидания реванша истекло';
        return;
      }
      pollInFlight = true;
      try {
        const active = await api('GET', '/me/active-game');
        if (active && active.game_id && active.game_id !== id) {
          cleanupRematch();
          location.href = '/game.html?id=' + active.game_id;
        }
      } catch {
        /* ignore polling errors */
      } finally {
        pollInFlight = false;
      }
    }, 2000);
  }

  function showEnd(info) {
    if (endShown) return;
    if (info === null && gameOverInfo !== null) info = gameOverInfo;
    if (info === null && !isSpectator()) {
      api('GET', '/me', undefined, { redirectOn401: false })
        .then((meFresh) => { if (meFresh) setBalance(meFresh.balance); })
        .catch(() => {});
    }
    endShown = true;
    clearEndTimer();
    updateCheckBanner();
    const aborted = state?.status === 'aborted';
    const res = state?.result;

    if (isSpectator()) {
      const body = h('div', { class: 'm-body' });
      let line = null;
      if (aborted) line = 'Партия отменена';
      else if (res === 'white') line = 'Победили белые';
      else if (res === 'black') line = 'Победили чёрные';
      else if (res === 'draw') line = 'Ничья';
      if (line) body.appendChild(h('p', { class: 'm-line' }, line));
      const reason = info?.end_reason ?? state?.end_reason ?? null;
      const reasonRu = reason === null ? null : (END_REASON_RU[reason] ?? reason);
      if (reasonRu) body.appendChild(h('p', { class: 'm-line' }, reasonRu));
      endBody = body;
      openModal({
        title: 'Партия завершена',
        titleAnim: 'none',
        dismissible: false,
        body,
        actions: [
          { label: 'В лобби', kind: 'ghost', onClick: () => { location.href = '/index.html'; } },
          { label: 'Новая партия', kind: 'gold', onClick: () => { location.href = '/index.html'; } },
        ],
      });
      document.querySelector('.modal')?.classList.add('game-end-modal');
      return;
    }

    let title;
    let anim = 'none';
    if (aborted) title = 'Партия отменена';
    else if (res === 'draw') title = 'Ничья';
    else if (res === state?.you) {
      title = 'Победа';
      anim = 'pop';
    } else if (res !== null && res !== undefined) {
      title = 'Поражение';
      anim = 'shake';
    } else {
      title = 'Партия завершена';
    }

    const body = h('div', { class: 'm-body' });
    const reason = info?.end_reason ?? state?.end_reason ?? null;
    const reasonRu = reason === null ? null : (END_REASON_RU[reason] ?? reason);
    if (reasonRu) body.appendChild(h('p', { class: 'm-line' }, reasonRu));
    endBody = body;
    fillEndInfo(info);

    const oppColor = state?.you === 'white' ? 'black' : 'white';
    const oppLogin = state?.players?.[oppColor]?.login;
    if (oppLogin) {
      body.appendChild(createUserSocialControls(oppLogin));
    }

    if (!aborted) {
      incomingRematchBox = h('div', { class: 'incoming-rematch', hidden: true });
      body.appendChild(incomingRematchBox);
    }

    const rematchMsg = h('p', { class: 'm-line rematch-status', hidden: true });
    body.appendChild(rematchMsg);
    rematchMsgRef = rematchMsg;

    const actions = [
      {
        label: 'В лобби',
        kind: 'ghost',
        onClick: () => {
          cleanupRematch();
          unbindIncomingRematchSync();
          location.href = '/index.html';
        },
      },
      {
        label: 'Новая партия',
        kind: 'ghost',
        onClick: () => {
          cleanupRematch();
          unbindIncomingRematchSync();
          location.href = '/index.html';
        },
      },
    ];

    if (!aborted) {
      actions.push({
        label: 'Реванш',
        kind: 'gold',
        onClick: () => {
          const btnEl = document.querySelector('.m-btnrow .btn-gold');
          rematchBtnRef = btnEl;
          onRematchClick(rematchMsg, btnEl);
          return false;
        },
      });
    }

    openModal({
      title,
      titleAnim: anim,
      dismissible: false,
      body,
      actions,
    });
    document.querySelector('.modal')?.classList.add('game-end-modal');

    if (!aborted) {
      bindIncomingRematchSync();
      refreshIncomingRematch();
    }
  }

  function renderIncomingRematch() {
    if (!incomingRematchBox) return;
    if (!incomingRematchInvite) {
      incomingRematchRenderedKey = null;
      incomingRematchBox.hidden = true;
      clear(incomingRematchBox);
      return;
    }
    const key = incomingRematchInvite.code + ':' + String(incomingRematchBusy);
    if (incomingRematchRenderedKey === key && !incomingRematchBox.hidden) return;
    incomingRematchRenderedKey = key;
    clear(incomingRematchBox);
    incomingRematchBox.hidden = false;

    const acceptBtn = h('button', {
      type: 'button',
      class: 'btn btn-gold btn-sm incoming-rematch-accept',
      disabled: incomingRematchBusy,
    }, 'Принять реванш');
    const declineBtn = h('button', {
      type: 'button',
      class: 'btn btn-ghost btn-sm incoming-rematch-decline',
      disabled: incomingRematchBusy,
    }, 'Отклонить');

    acceptBtn.addEventListener('click', () => handleIncomingRematchAction('accept'));
    declineBtn.addEventListener('click', () => handleIncomingRematchAction('decline'));

    incomingRematchBox.append(
      h('p', { class: 'm-line incoming-rematch-title' }, 'Соперник предлагает реванш'),
      h('div', { class: 'incoming-rematch-actions' }, acceptBtn, declineBtn),
    );
  }

  function resetIncomingRematchState() {
    incomingRematchEpoch += 1;
    incomingRematchBusy = false;
    incomingRematchRefreshQueued = false;
    incomingRematchExpiryCheckedKey = null;
    clearIncomingRematchExpiry();
    incomingRematchInvite = null;
    renderIncomingRematch();
  }

  function setIncomingRematchInvite(invite) {
    clearIncomingRematchExpiry();
    incomingRematchInvite = invite;
    renderIncomingRematch();
    if (!invite || !invite.expires_at) {
      incomingRematchExpiryCheckedKey = null;
      return;
    }
    const expiresMs = Date.parse(invite.expires_at);
    if (!Number.isFinite(expiresMs)) return;

    const inviteKey = invite.code + '|' + String(invite.expires_at);
    if (incomingRematchExpiryCheckedKey === inviteKey) {
      return;
    }

    const rawDelay = expiresMs - Date.now();
    if (rawDelay <= 0) {
      // Клиентские часы спешат: сервер считает инвайт действующим.
      // Не планируем циклический таймер; дальнейшая синхронизация идёт через события уведомлений.
      incomingRematchExpiryCheckedKey = inviteKey;
      return;
    }

    const delay = Math.min(rawDelay + 150, 2147483647);
    incomingRematchExpiryTimer = setTimeout(() => {
      incomingRematchExpiryTimer = null;
      incomingRematchExpiryCheckedKey = inviteKey;
      refreshIncomingRematch();
    }, delay);
  }

  async function refreshIncomingRematch() {
    if (!endShown || !incomingRematchBox || state === null || state.status !== 'finished' || isSpectator()) return;
    if (incomingRematchBusy) return;
    if (incomingRematchInFlight) {
      incomingRematchRefreshQueued = true;
      return;
    }
    const myEpoch = incomingRematchEpoch;
    incomingRematchInFlight = true;
    try {
      const res = await api('GET', '/games/' + id + '/rematch/incoming', undefined, { redirectOn401: false });
      if (incomingRematchBusy || myEpoch !== incomingRematchEpoch) return;
      const invite = res && res.invite && typeof res.invite.code === 'string' ? res.invite : null;
      setIncomingRematchInvite(invite);
    } catch {
      /* сохраняем текущее состояние до следующей синхронизации */
    } finally {
      incomingRematchInFlight = false;
      if (incomingRematchRefreshQueued && !incomingRematchBusy) {
        incomingRematchRefreshQueued = false;
        refreshIncomingRematch();
      }
    }
  }

  async function handleIncomingRematchAction(action) {
    if (incomingRematchBusy || !incomingRematchInvite) return;
    const invite = incomingRematchInvite;
    const code = invite.code;
    const notifId = invite.notification_id ?? null;
    incomingRematchEpoch += 1;
    incomingRematchBusy = true;
    renderIncomingRematch();

    try {
      if (action === 'accept') {
        const res = await api('POST', '/invites/' + encodeURIComponent(code) + '/accept');
        if (notifId !== null) {
          const detail = commitNotificationAction(notifId, {
            action_state: 'accepted',
            allowed_actions: [],
            game_id: res?.game_id ?? null,
          });
          window.dispatchEvent(new CustomEvent('chessdep:notifications-updated', { detail }));
        }
        if (res && res.game_id) {
          resetIncomingRematchState();
          cleanupRematch();
          unbindIncomingRematchSync();
          location.href = '/game.html?id=' + encodeURIComponent(res.game_id);
          return;
        }
      } else {
        await api('POST', '/invites/' + encodeURIComponent(code) + '/decline');
        if (notifId !== null) {
          const detail = commitNotificationAction(notifId, {
            action_state: 'declined',
            allowed_actions: [],
            game_id: null,
          });
          window.dispatchEvent(new CustomEvent('chessdep:notifications-updated', { detail }));
        }
        resetIncomingRematchState();
        toast('Реванш отклонён', 'info');
        pollNotifications();
        return;
      }
    } catch (e) {
      toast(e?.message || 'Ошибка обработки реванша', 'error');
      const terminalCodes = new Set([
        'INVITE_NOT_FOUND', 'INVITE_EXPIRED', 'INVITE_DECLINED',
        'INVITE_ALREADY_HANDLED', 'FORBIDDEN', 'USER_BANNED', 'CONTACT_BLOCKED',
      ]);
      if (e && terminalCodes.has(e.code)) {
        resetIncomingRematchState();
        pollNotifications();
        refreshIncomingRematch();
        return;
      }
      incomingRematchBusy = false;
      renderIncomingRematch();
      return;
    }
    incomingRematchBusy = false;
    renderIncomingRematch();
  }

  // ---- рендер ----
  function pieceAt(square) {
    for (const cell of state?.board ?? []) {
      if (cell.square === square) return cell;
    }
    return null;
  }

  function boardRender() {
    if (viewing !== null) {
      const lastAction = viewing.kind === 'move'
        ? { kind: 'move', ...viewing.payload }
        : (viewing.kind === 'dep' ? { kind: 'dep', ...viewing.payload } : null);
      boardApi.render(
        { ...state, board: viewing.board, check_square: viewing.check_square, last_action: lastAction },
        {},
      );
      return;
    }
    const opts = {};
    if (mode === 'idle' && selected !== null) {
      opts.selected = selected;
      opts.hints = [];
      opts.captures = [];
      const srcCell = pieceAt(selected);
      for (const uci of state?.legal_moves ?? []) {
        if (uci.slice(0, 2) !== selected) continue;
        const to = uci.slice(2, 4);
        const isEnPassant = srcCell?.piece === 'P' && selected[0] !== to[0] && !pieceAt(to);
        if (pieceAt(to) || isEnPassant) opts.captures.push(to);
        else opts.hints.push(to);
      }
    }
    if (mode === 'dep_piece' && depOptions !== null) {
      opts.depPickable = depOptions.pieces.map((p) => p.square);
    }
    if (mode === 'dep_target' && depPiece !== null) {
      opts.selected = depPiece.square;
    }
    boardApi.render(state, opts);
  }

  function panelFor(color) {
    if (state === null) return null;
    const bottom = state.you === 'black' ? 'black' : 'white';
    return color === bottom ? youPanel : oppPanel;
  }

  function renderPanels() {
    if (state === null) return;
    const isClassic = isClassicGame();
    for (const color of ['white', 'black']) {
      const panel = panelFor(color);
      if (panel === null) continue;
      const info = state.players?.[color];
      const loadout = info?.loadout ?? {};
      const king = panel.querySelector('.p-king');
      king.replaceChildren(pieceNode(loadout, 'K', color, 'p-king-img'));
      panel.querySelector('.p-login').textContent = info?.login ?? '—';
      panel.querySelector('.p-elo').textContent = 'Elo ' + (info?.elo ?? '—');
      const depsEl = panel.querySelector('.p-deps');
      if (isClassic) {
        depsEl.hidden = true;
        depsEl.textContent = '';
      } else {
        depsEl.hidden = false;
        const used = color === 'white' ? state.deps.white_used : state.deps.black_used;
        depsEl.textContent = 'депов ' + used + '/' + state.deps.limit;
      }
    }
  }

  // Часы: локальный тик от момента получения состояния.
  function clockTick() {
    if (state === null) return;
    // Во время анимации депа часы стоят: сервер даёт депающему паузу (DEP_CLOCK_PAUSE_MS).
    if (fxPending > 0) return;
    const clocks = state.clocks;
    const delta = Math.max(0, (performance.now() - receivedAt) - pauseRemainMs);
    for (const color of ['white', 'black']) {
      const panel = panelFor(color);
      if (panel === null) continue;
      const el = panel.querySelector('.p-clock');
      const running = clocks.running === color;
      let ms = color === 'white' ? clocks.white_ms : clocks.black_ms;
      if (running) ms -= delta;
      el.textContent = fmtClock(ms);
      panel.classList.toggle('is-turn', running);
      el.classList.toggle('is-low', running && ms < 10000);
    }
  }

  // ---- кнопки ----
  function myDepsUsed() {
    if (state === null) return 0;
    return state.you === 'white' ? state.deps.white_used : state.deps.black_used;
  }

  function depBlockedReason() {
    if (state === null) return 'GAME_NOT_ACTIVE';
    if ((state.mode ?? 'dep') === 'classic') return 'DEP_DISABLED';
    if (state.status !== 'active') return 'GAME_NOT_ACTIVE';
    if (state.turn !== state.you) return 'NOT_YOUR_TURN';
    if (state.check_square !== null && state.check_square !== undefined) return 'IN_CHECK';
    if (state.deps.used_this_turn) return 'DEP_ALREADY_USED_THIS_TURN';
    if (myDepsUsed() >= state.deps.limit) return 'DEP_LIMIT_REACHED';
    return null;
  }

  function depClickable() {
    if (viewing !== null || isSpectator() || restoring) return false;
    if ((state?.mode ?? 'dep') === 'classic') return false;
    if (state === null || mode !== 'idle' || busy || fxPending > 0 || forbidden) return false;
    return depBlockedReason() === null;
  }

  function actionClickable() {
    return state !== null && !isSpectator() && !restoring && state.status === 'active' && !busy && fxPending === 0 && !forbidden;
  }

  function queuedActionValid(expectedVersion, kind, extra) {
    if (state === null || forbidden || isSpectator()) return false;
    if (state.status !== 'active') return false;
    if (state.version !== expectedVersion) return false;
    if (kind === 'move') {
      if (viewing !== null || mode !== 'idle') return false;
      if (state.turn !== state.you) return false;
      if (!(state.legal_moves ?? []).includes(extra)) return false;
      return true;
    }
    if (kind === 'dep') {
      if (isClassicGame() || viewing !== null) return false;
      if (state.turn !== state.you) return false;
      if (state.check_square !== null && state.check_square !== undefined) return false;
      if (state.deps.used_this_turn || myDepsUsed() >= state.deps.limit) return false;
      return true;
    }
    if (kind === '/draw/offer') {
      return state.draw_offer_by === null;
    }
    if (kind === '/draw/accept' || kind === '/draw/decline') {
      return state.draw_offer_by !== null && state.draw_offer_by !== state.you;
    }
    if (kind === '/resign') {
      return true;
    }
    return false;
  }

  function updateButtons() {
    const isClassic = isClassicGame();
    if (isClassic) {
      btnDep.hidden = true;
      btnDep.disabled = true;
    } else {
      btnDep.hidden = false;
      const reason = depBlockedReason();
      const depOk = depClickable();
      btnDep.disabled = !depOk;
      if (reason !== null) btnDep.title = DEP_REASON_RU[reason] ?? reason;
      else btnDep.removeAttribute('title');
      depCountEl.textContent = state === null
        ? ''
        : ' · осталось ' + (state.deps.limit - myDepsUsed());
    }
    const drawOfferActive = state !== null && state.draw_offer_by !== null;
    const drawOfferMine = state !== null && state.draw_offer_by === state.you;
    const drawOfferOpp = drawOfferActive && !drawOfferMine;
    btnDraw.disabled = !actionClickable() || drawOfferActive;
    if (drawOfferMine) btnDraw.textContent = 'Ничья предложена';
    else btnDraw.textContent = 'Предложить ничью';
    drawAccept.disabled = !actionClickable() || !drawOfferOpp;
    drawDecline.disabled = !actionClickable() || !drawOfferOpp;
    btnResign.disabled = !actionClickable();
    boardRender();
  }

  function onDepClick() {
    if ((state?.mode ?? 'dep') === 'classic') {
      toast('Деп недоступен в этом режиме', 'error');
      return;
    }
    if (!depClickable()) {
      const reason = depBlockedReason();
      if (reason !== null && reason !== 'NOT_YOUR_TURN') {
        const msg = DEP_REASON_RU[reason] ?? (reason === 'DEP_DISABLED' ? 'Деп недоступен в этом режиме' : reason);
        toast(msg, 'error');
      }
      return;
    }
    const expectedVersion = state.version;
    busy = true;
    updateButtons();
    enqueue(async () => {
      try {
        if (!queuedActionValid(expectedVersion, 'dep')) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        const opts = await api('GET', '/games/' + id + '/dep-options');
        if (!queuedActionValid(expectedVersion, 'dep')) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        if (opts.available === false) {
          toast(DEP_REASON_RU[opts.unavailable_reason] ?? 'Деп недоступен', 'error');
        } else {
          depOptions = opts;
          depPiece = null;
          depTarget = null;
          mode = 'dep_piece';
          selected = null;
          depHint.hidden = false;
          renderDepPanel();
          boardRender();
        }
      } catch (e) {
        toast(e.message, 'error');
      } finally {
        busy = false;
        updateButtons();
      }
    });
  }

  function cancelDep() {
    mode = 'idle';
    depOptions = null;
    depPiece = null;
    depTarget = null;
    depHint.hidden = true;
    renderDepPanel();
    boardRender();
    updateButtons();
  }

  function chooseDepPiece(square) {
    if (viewing !== null) return;
    depPiece = depOptions?.pieces?.find((p) => p.square === square) ?? null;
    if (depPiece === null) {
      cancelDep();
      return;
    }
    mode = 'dep_target';
    depHint.hidden = true;
    renderDepPanel();
    boardRender();
  }

  function renderDepPanel() {
    clear(depPanel);
    const loadout = state?.players?.[state?.you]?.loadout ?? {};

    if (mode === 'dep_piece' && depOptions !== null) {
      depPanel.hidden = false;
      const title = h('h4', { class: 'card-title' }, 'Деп: выберите фигуру');
      const riskNote = h('p', { class: 'dep-risk-note' },
        'Выберите фигуру на доске или в списке. Деп тратит ход; при неудаче фигура сгорит.'
      );
      const grid = h('div', { class: 'dep-grid' });

      for (const p of depOptions.pieces ?? []) {
        const card = h('button', {
          type: 'button',
          class: ['dep-card', 'dep-card-source'],
          'data-square': p.square,
          'aria-label': (PIECE_NAME_RU[p.piece] ?? p.piece) + ' на ' + p.square,
        });
        const g = pieceNode(loadout, p.piece, state.you, 'dep-card-glyph');
        const name = h('b', { class: 'dep-card-name' }, PIECE_NAME_RU[p.piece] ?? p.piece);
        const sq = h('span', { class: 'dep-card-square mono' }, p.square);
        const allowedCount = (p.targets ?? []).filter((t) => t.allowed).length;
        const sub = h('span', { class: 'dep-card-sub' }, allowedCount > 0 ? (allowedCount + (allowedCount === 1 ? ' вариант' : ' варианта')) : 'нет целей');

        card.appendChild(g);
        card.appendChild(name);
        card.appendChild(sq);
        card.appendChild(sub);
        card.addEventListener('click', () => chooseDepPiece(p.square));
        grid.appendChild(card);
      }

      const cancelBtn = h('button', {
        type: 'button',
        class: 'btn btn-ghost btn-block',
      }, 'Отмена');
      cancelBtn.addEventListener('click', () => cancelDep());

      depPanel.appendChild(title);
      depPanel.appendChild(riskNote);
      depPanel.appendChild(grid);
      depPanel.appendChild(h('div', { class: 'dep-btnrow' }, cancelBtn));
    } else if (mode === 'dep_target' && depPiece !== null) {
      depPanel.hidden = false;
      const title = h('h4', { class: 'card-title' },
        glyph(depPiece.piece, state.you) + ' ' + (PIECE_NAME_RU[depPiece.piece] ?? depPiece.piece) + ' ' + depPiece.square + ' → цель депа'
      );
      const riskNote = h('p', { class: 'dep-risk-note' },
        'Нажмите фигуру для депа. Деп выполняется сразу и тратит ход; при неудаче фигура сгорит.'
      );
      const grid = h('div', { class: 'dep-grid' });

      for (const target of depPiece.targets ?? []) {
        const card = h('button', {
          type: 'button',
          class: ['dep-card', 'dep-card-target', target.allowed ? 'allowed' : 'disabled'],
          'data-piece': target.piece,
          'aria-label': (PIECE_NAME_RU[target.piece] ?? target.piece) + (target.allowed ? (' шанс ' + target.chance_text) : ' недоступно'),
        });
        const g = pieceNode(loadout, target.piece, state.you, 'dep-card-glyph');
        const name = h('b', { class: 'dep-card-name' }, PIECE_NAME_RU[target.piece] ?? target.piece);

        card.appendChild(g);
        card.appendChild(name);

        if (target.allowed) {
          const chance = h('span', { class: 'dep-card-chance mono' }, 'шанс ' + target.chance_text);
          card.appendChild(chance);
          card.addEventListener('click', () => {
            if (!target.allowed) return;
            sendDep(depPiece, target);
          });
        } else {
          card.disabled = true;
          const reasonText = DEP_REASON_RU[target.reason] ?? target.reason ?? 'недоступно';
          const note = h('small', { class: 'dep-card-reason' }, reasonText);
          card.appendChild(note);
        }
        grid.appendChild(card);
      }

      const backBtn = h('button', {
        type: 'button',
        class: 'btn btn-ghost btn-block',
      }, 'Назад');
      backBtn.addEventListener('click', () => {
        mode = 'dep_piece';
        depPiece = null;
        depTarget = null;
        depHint.hidden = false;
        renderDepPanel();
        boardRender();
      });

      const cancelBtn = h('button', {
        type: 'button',
        class: 'btn btn-ghost btn-block',
      }, 'Отмена');
      cancelBtn.addEventListener('click', () => cancelDep());

      depPanel.appendChild(title);
      depPanel.appendChild(riskNote);
      depPanel.appendChild(grid);
      depPanel.appendChild(h('div', { class: 'dep-btnrow' }, backBtn, cancelBtn));
    } else {
      depPanel.hidden = true;
    }
  }

  function sendDep(pieceObj, targetObj) {
    if (isClassicGame() || mode !== 'dep_target' || viewing !== null || isSpectator()) return;
    const p = pieceObj ?? depPiece;
    const t = targetObj ?? depTarget;
    if (!p || !t || !t.allowed) return;
    if (busy || fxPending > 0 || forbidden) return;
    if (!state || state.status !== 'active' || state.turn !== state.you) return;
    if (state.deps.used_this_turn || myDepsUsed() >= state.deps.limit) return;

    const square = p.square;
    const target = t.piece;
    const expectedVersion = state.version;

    cancelDep();
    busy = true;
    fxPending += 1;
    updateButtons();

    enqueue(async () => {
      try {
        if (!queuedActionValid(expectedVersion, 'dep')) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        const res = await api('POST', '/games/' + id + '/dep', {
          square,
          target,
          expected_version: expectedVersion,
        });
        const stateReceivedAt = performance.now();
        if (viewing === null) {
          await playDep(boardApi, res, { mine: true, shouldApply: () => viewing === null });
        }
        applyState(res.state, stateReceivedAt);
      } catch (e) {
        toast(e.message, 'error');
        if (e.code === 'VERSION_CONFLICT' || e.code === 'TIME_EXPIRED') await refreshState();
      } finally {
        fxPending = Math.max(0, fxPending - 1);
        busy = false;
        updateButtons();
      }
    });
  }

  // ---- клики и перетаскивание на доске ----
  function interactionAllowed() {
    if (state === null || forbidden || restoring || isSpectator()) return false;
    if (viewing !== null || mode !== 'idle') return false;
    if (state.status !== 'active') return false;
    if (state.turn !== state.you) return false;
    if (busy || fxPending > 0) return false;
    return true;
  }

  function canDrag(square) {
    if (viewing !== null) return false;
    if (isSpectator()) return false;
    if (mode !== 'idle') return false;
    if (busy || fxPending > 0 || forbidden || restoring) return false;
    if (state === null || state.status !== 'active') return false;
    if (state.turn !== state.you) return false;
    if (!square || typeof square !== 'string') return false;

    const cell = pieceAt(square);
    if (cell === null || cell.color !== state.you) return false;

    return (state.legal_moves ?? []).some((uci) => uci.slice(0, 2) === square);
  }

  function onDragStart(square) {
    if (!canDrag(square)) return;
    selected = square;
    boardRender();
  }

  function onPieceDrop(from, to) {
    if (!canDrag(from)) return;
    if (!to || typeof to !== 'string' || from === to) return;

    const matches = (state?.legal_moves ?? []).filter(
      (uci) => uci.slice(0, 2) === from && uci.slice(2, 4) === to
    );
    if (matches.length === 0) return;

    if (matches.some((uci) => uci.length > 4)) {
      openPromotion(matches);
    } else {
      sendMove(from + to);
    }
  }

  function onSquareClick(name) {
    if (viewing !== null) return;
    if (isSpectator()) return;
    if (isClassicGame() && (mode === 'dep_piece' || mode === 'dep_target')) {
      cancelDep();
      return;
    }
    if (mode === 'dep_piece') {
      if (depOptions !== null && depOptions.pieces.some((p) => p.square === name)) {
        chooseDepPiece(name);
      } else {
        cancelDep();
      }
      return;
    }
    if (mode === 'dep_target') {
      if (depOptions !== null && depOptions.pieces.some((p) => p.square === name)) {
        chooseDepPiece(name);
      }
      return;
    }
    if (mode !== 'idle') return;
    if (!interactionAllowed()) return;
    const cell = pieceAt(name);
    if (selected !== null) {
      const matches = (state.legal_moves ?? []).filter((uci) => uci.slice(0, 2) === selected && uci.slice(2, 4) === name);
      if (matches.length > 0) {
        if (matches.some((uci) => uci.length > 4)) openPromotion(matches);
        else sendMove(selected + name);
        return;
      }
    }
    if (cell !== null && cell.color === state.you) {
      selected = selected === name ? null : name;
      boardRender();
    } else {
      selected = null;
      boardRender();
    }
  }

  function openPromotion(matches) {
    if (!interactionAllowed()) return;
    const expectedVersion = state.version;
    let picked = false;
    let session = null;
    const body = h('div', { class: 'promo-row' });
    for (const suffix of ['q', 'r', 'b', 'n']) {
      const uci = matches.find((m) => m[4] === suffix);
      if (uci === undefined) continue;
      const upper = suffix.toUpperCase();
      const btn = h('button', { type: 'button', class: 'promo-btn', title: PIECE_NAME_RU[upper] });
      const g = pieceNode(state.players[state.you].loadout, upper, state.you, 'glyph');
      btn.appendChild(g);
      btn.appendChild(h('span', { class: 'promo-name' }, PIECE_NAME_RU[upper]));
      btn.addEventListener('click', () => {
        if (picked) return;
        picked = true;
        if (session && session.stale) {
          closePromo();
          toast(STALE_POS_MSG, 'info');
          return;
        }
        if (activeActionModal === session) activeActionModal = null;
        closePromo();
        if (!interactionAllowed() || state.version !== expectedVersion || !(state.legal_moves ?? []).includes(uci)) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        sendMove(uci, expectedVersion);
      });
      body.appendChild(btn);
    }
    const closePromo = openModal({
      title: 'Превращение пешки',
      titleAnim: 'none',
      body,
      dismissible: true,
      onDismiss: () => {
        if (activeActionModal === session) activeActionModal = null;
      },
    });
    session = { kind: 'promo', version: expectedVersion, stale: false, close: closePromo };
    activeActionModal = session;
  }

  function sendMove(uci, pinnedVersion = null) {
    if (!interactionAllowed()) return;
    const expectedVersion = pinnedVersion !== null ? pinnedVersion : state.version;
    if (state.version !== expectedVersion || !(state.legal_moves ?? []).includes(uci)) {
      toast(STALE_POS_MSG, 'info');
      return;
    }
    selected = null;
    busy = true;
    boardRender();
    updateButtons();
    enqueue(async () => {
      try {
        if (!queuedActionValid(expectedVersion, 'move', uci)) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        const res = await api('POST', '/games/' + id + '/move', { uci, expected_version: expectedVersion });
        applyState(res);
      } catch (e) {
        toast(e.message, 'error');
        if (e.code === 'VERSION_CONFLICT' || e.code === 'TIME_EXPIRED') await refreshState();
      } finally {
        busy = false;
        updateButtons();
      }
    });
  }

  async function refreshState() {
    try {
      const s = await api('GET', '/games/' + id);
      applyState(s, performance.now());
    } catch {
      /* состояние придёт по WS */
    }
  }

  async function gameAction(pathSuffix) {
    if (!actionClickable()) return;
    if (pathSuffix === '/draw/offer' && state.draw_offer_by !== null) return;
    if ((pathSuffix === '/draw/accept' || pathSuffix === '/draw/decline')
      && !(state.draw_offer_by !== null && state.draw_offer_by !== state.you)) return;
    const expectedVersion = state.version;
    busy = true;
    updateButtons();
    enqueue(async () => {
      try {
        if (!queuedActionValid(expectedVersion, pathSuffix)) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        const res = await api('POST', '/games/' + id + pathSuffix, { expected_version: expectedVersion });
        applyState(res);
      } catch (e) {
        toast(e.message, 'error');
        if (e.code === 'VERSION_CONFLICT' || e.code === 'TIME_EXPIRED') await refreshState();
      } finally {
        busy = false;
        updateButtons();
      }
    });
  }

  async function onResign() {
    if (!actionClickable()) return;
    const expectedVersion = state.version;
    const session = { kind: 'resign', version: expectedVersion, stale: false, close: null };
    activeActionModal = session;
    const ok = await confirmModal('Сдаться?', 'Партия будет засчитана как поражение.', 'Сдаться', 'danger', {
      onHandle: (closeHandle) => {
        session.close = closeHandle;
      },
    });
    if (activeActionModal === session) activeActionModal = null;
    if (!ok) return;
    if (session.stale || !actionClickable() || state.version !== expectedVersion) {
      toast(STALE_POS_MSG, 'info');
      return;
    }
    busy = true;
    updateButtons();
    enqueue(async () => {
      try {
        if (!queuedActionValid(expectedVersion, '/resign')) {
          toast(STALE_POS_MSG, 'info');
          return;
        }
        const res = await api('POST', '/games/' + id + '/resign', { expected_version: expectedVersion });
        applyState(res);
      } catch (e) {
        toast(e.message, 'error');
        if (e.code === 'VERSION_CONFLICT' || e.code === 'TIME_EXPIRED') await refreshState();
      } finally {
        busy = false;
        updateButtons();
      }
    });
  }

  // ---- история ходов: просмотр позиции ----
  function viewEvent(ev) {
    if (state === null || ev === null || typeof ev !== 'object' || typeof ev.seq !== 'number') return;
    if (mode !== 'idle') cancelDep();
    viewing = ev;
    moves.select(ev.seq);
    const moveNum = Math.max(1, Math.floor(((ev.ply ?? 1) - 1) / 2) + 1);
    viewBannerText.textContent = 'Просмотр позиции · ход ' + moveNum;
    viewBanner.hidden = false;
    updateCheckBanner();
    updateButtons();
    boardRender();
  }

  function exitView() {
    if (viewing === null) return;
    viewing = null;
    moves.select(null);
    viewBanner.hidden = true;
    updateCheckBanner();
    updateButtons();
    boardRender();
  }

  function loadEvents(after) {
    eventsChain = eventsChain.then(async () => {
      const path = after
        ? '/games/' + id + '/events?after_seq=' + moves.lastSeq()
        : '/games/' + id + '/events';
      try {
        const res = await api('GET', path);
        if (after) moves.appendEvents(res.events);
        else moves.setEvents(res.events);
      } catch (e) {
        console.error(e);
      }
    });
    return eventsChain;
  }

  // ---- WS ----
  function onMessage(msg) {
    if (msg.type === 'state') {
      const stateReceivedAt = performance.now();
      enqueue(() => applyState(msg.data, stateReceivedAt));
    } else if (msg.type === 'dep') {
      const data = msg.data;
      if (data && data.by !== (state?.you ?? null) && viewing === null) {
        fxPending += 1;
        updateButtons();
        enqueue(async () => {
          try {
            if (viewing === null) await playDep(boardApi, data, { mine: false, shouldApply: () => viewing === null });
          } finally {
            fxPending = Math.max(0, fxPending - 1);
            updateButtons();
          }
        });
      }
    } else if (msg.type === 'game_over') {
      enqueue(() => rememberGameOver(msg.data));
    } else if (msg.type === 'chat') {
      chat.onWsChat(msg.data);
    }
  }

  function onStatus(status) {
    if (status === 'online') {
      forbidden = false;
      connIndicator.hidden = true;
      updateButtons();
      if (wsOpenedOnce) chat.load();
      wsOpenedOnce = true;
    } else if (status === 'reconnecting') {
      connIndicator.hidden = false;
      connIndicator.textContent = 'Соединение потеряно, переподключаемся…';
    } else if (status === 'forbidden') {
      forbidden = true;
      connIndicator.hidden = false;
      connIndicator.textContent = 'Нет доступа к партии.';
      updateButtons();
    }
  }

  // ---- запуск ----
  try {
    applyState(await api('GET', '/games/' + id));
  } catch (e) {
    const noGame = h('div', { class: 'card center-note' },
      h('p', {}, e.message || 'Партия недоступна.'),
      h('a', { href: '/index.html', class: 'btn btn-gold' }, 'В лобби'),
    );
    clear(gameMain);
    gameMain.appendChild(noGame);
    return;
  }

  ensureClockTimer();
  chat.load();
  ensureConnection();
}
