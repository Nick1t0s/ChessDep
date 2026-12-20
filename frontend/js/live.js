import { api } from './api.js';
import { h, clear } from './dom.js';
import { initLayout } from './layout.js';
import { toast } from './toast.js';

await initLayout({ auth: 'required', active: 'live' });

const main = h('main', { class: 'wrap-wide live' });

const grid = h('div', { class: 'lv-grid' });
const empty = h('div', { hidden: true },
  h('p', { class: 'lv-empty' }, 'Сейчас никто не играет.'),
  h('a', { href: '/index.html', class: 'btn btn-ghost btn-sm' }, 'Сыграть'),
);

main.append(
  h('h1', { class: 'page-title' }, 'Идут партии'),
  h('p', { class: 'lv-hint' }, 'Обновляется каждые 10 секунд'),
  grid,
  empty,
);
document.body.appendChild(main);

let errored = false;
let liveInFlight = false;
let liveTimer = null;

function gameCard(g) {
  const isClassic = g.mode === 'classic';
  const modeText = isClassic ? 'Обычные шахматы' : 'С депом';
  const metaText = modeText
    + ' · ' + g.time_control
    + ' · ход ' + (Math.floor(g.ply / 2) + 1)
    + (isClassic ? '' : ' · депов ' + (g.deps_used ?? 0));

  return h('div', { class: 'card lv-card' },
    h('div', { class: 'lv-players' },
      h('b', null, g.white.login),
      h('span', { class: 'lv-elo' }, '(' + g.white.elo + ')'),
      h('span', { class: 'lv-vs' }, 'vs'),
      h('b', null, g.black.login),
      h('span', { class: 'lv-elo' }, '(' + g.black.elo + ')'),
    ),
    h('p', { class: 'lv-meta' }, metaText),
    h('a', { href: '/game.html?id=' + g.id, class: 'btn btn-gold btn-sm' }, 'Смотреть'),
  );
}

async function reload() {
  if (liveInFlight || document.visibilityState !== 'visible') return;
  liveInFlight = true;
  let games;
  try {
    games = await api('GET', '/games/live?limit=50');
  } catch (e) {
    if (!errored) {
      errored = true;
      toast(e.message, 'error');
    }
    return;
  } finally {
    liveInFlight = false;
  }
  errored = false;
  clear(grid);
  if (games.length) {
    for (const g of games) grid.appendChild(gameCard(g));
    grid.hidden = false;
    empty.hidden = true;
  } else {
    grid.hidden = true;
    empty.hidden = false;
  }
}

function startLiveTimer() {
  if (liveTimer === null) {
    liveTimer = setInterval(reload, 10000);
  }
}

await reload();
startLiveTimer();
window.addEventListener('pagehide', () => {
  if (liveTimer !== null) {
    clearInterval(liveTimer);
    liveTimer = null;
  }
});
window.addEventListener('pageshow', (e) => {
  if (e && e.persisted) {
    reload();
    startLiveTimer();
  }
});
