import { setupNotificationCenter } from './notification-center.js';
import { startPresenceHeartbeat } from './presence.js';
import { api } from './api.js';
import { h } from './dom.js';

const SECTIONS = [
  ['Играть', '/index.html', 'play'],
  ['Друзья', '/friends.html', 'friends'],
  ['Смотреть', '/live.html', 'live'],
  ['Магазин', '/cases.html', 'cases'],
  ['Инвентарь', '/inventory.html', 'inventory'],
  ['Апгрейд', '/upgrade.html', 'upgrade'],
  ['Маркет', '/market.html', 'market'],
  ['Лидеры', '/leaderboard.html', 'leaderboard'],
];

const TABBAR = [
  ['Играть', '/index.html', 'play'],
  ['Друзья', '/friends.html', 'friends'],
  ['Магазин', '/cases.html', 'cases'],
  ['Инвентарь', '/inventory.html', 'inventory'],
  ['Маркет', '/market.html', 'market'],
];

const MORE = [
  ['Смотреть', '/live.html', 'live'],
  ['Апгрейд', '/upgrade.html', 'upgrade'],
  ['Лидеры', '/leaderboard.html', 'leaderboard'],
  ['Подарки', '/gifts.html', 'gifts'],
  ['Настройки', '/social-settings.html', 'settings'],
  ['Профиль', '/profile.html', 'profile'],
];

let balanceEl = null;
let giftBadgeSeq = 0;

function ensureSocialStyles() {
  if (!document.querySelector('link[href*="social.css"]')) {
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = '/css/social.css';
    document.head.appendChild(link);
  }
}


export async function initLayout({ auth = 'required', active = '' } = {}) {
  let me = null;
  if (auth === 'required') {
    me = await api('GET', '/me');
  } else if (auth === 'optional') {
    try {
      me = await api('GET', '/me', undefined, { redirectOn401: false });
    } catch {
      me = null;
    }
  }

  const header = h('header', { class: 'topbar' });
  header.appendChild(h('a', { class: 'logo', href: '/index.html' }, 'ChessDep'));

  if (auth !== 'none') {
    const nav = h('nav', { class: 'topnav' });
    for (const [label, href, key] of SECTIONS) {
      nav.appendChild(h('a', { href, class: key === active ? 'active' : '' }, label));
    }
    header.appendChild(nav);

    const right = h('div', { class: 'topbar-right' });
    if (me !== null) {
      ensureSocialStyles();
      balanceEl = h('span', { class: 'balance pill' }, h('b', { id: 'balance-num' }, fmtBalance(me.balance)));
      right.appendChild(balanceEl);
      right.appendChild(h('a', { class: 'pill gift-badge', href: '/gifts.html' }, 'Подарки'));

      const bell = setupNotificationCenter();
      right.appendChild(bell);

      right.appendChild(h('a', { class: 'pill login-link', href: '/profile.html' }, me.login));
      if (me.role === 'admin') {
        right.appendChild(h('a', { class: 'pill admin-link', href: '/admin.html' }, 'Админка'));
      }
      const out = h('button', { type: 'button', class: 'btn btn-ghost btn-sm btn-logout' }, 'Выйти');
      out.addEventListener('click', logout);
      right.appendChild(out);
      loadGiftBadge();
      startPresenceHeartbeat();
      // Legacy sale-toast poll stopped: central notification-center handles market_sale toasts & sound
      window.addEventListener('chessdep:market-sale', refreshBalanceOnSale);
      window.addEventListener('chessdep:gift-received', loadGiftBadge);
      window.addEventListener('chessdep:notifications-updated', onNotificationsUpdated);
    } else {
      right.appendChild(h('a', { class: 'pill', href: '/login.html' }, 'Войти'));
    }
    header.appendChild(right);
  }

  document.body.prepend(header);

  if (auth !== 'none') {
    const tabbar = h('nav', { class: 'tabbar' });
    for (const [label, href, key] of TABBAR) {
      const cls = [key === active ? 'active' : '', key === 'market' ? 'tabbar-market' : ''].filter(Boolean).join(' ');
      tabbar.appendChild(h('a', { href, class: cls }, label));
    }
    const inMore = MORE.some(([, , key]) => key === active) || (active === 'admin' && me !== null && me.role === 'admin');
    const moreBtnClasses = ['tabbar-more-btn', inMore ? 'active' : '', active === 'market' ? 'tabbar-more-market-active' : ''].filter(Boolean);
    const moreBtn = h('button', { type: 'button', class: moreBtnClasses }, 'Ещё');
    moreBtn.setAttribute('aria-expanded', 'false');
    const moreMenu = h('nav', { class: 'tabbar-menu', hidden: true });
    moreMenu.appendChild(h('a', {
      href: '/market.html',
      class: ['tabbar-more-market', active === 'market' ? 'active' : ''].filter(Boolean).join(' '),
    }, 'Маркет'));
    for (const [label, href, key] of MORE) {
      const attrs = { href, class: key === active ? 'active' : '' };
      if (key === 'gifts') {
        attrs.class = [attrs.class, 'gift-badge'].filter(Boolean).join(' ');
      }
      moreMenu.appendChild(h('a', attrs, label));
    }
    if (me !== null && me.role === 'admin') {
      moreMenu.appendChild(h('a', { href: '/admin.html', class: active === 'admin' ? 'active' : '' }, 'Админка'));
    }
    if (me !== null) {
      const menuOut = h('button', { type: 'button', class: 'tabbar-menu-logout' }, 'Выйти');
      menuOut.addEventListener('click', logout);
      moreMenu.appendChild(menuOut);
    }
    moreBtn.addEventListener('click', () => {
      moreMenu.hidden = !moreMenu.hidden;
      moreBtn.setAttribute('aria-expanded', String(!moreMenu.hidden));
    });
    tabbar.appendChild(moreBtn);
    document.body.appendChild(moreMenu);
    document.body.appendChild(tabbar);
  }

  return me;
}

export function setBalance(n) {
  if (balanceEl === null) return;
  const num = balanceEl.querySelector('#balance-num');
  if (num) num.textContent = fmtBalance(n);
}

async function refreshBalanceOnSale() {
  try {
    const fresh = await api('GET', '/me', undefined, { redirectOn401: false });
    if (fresh) setBalance(fresh.balance);
  } catch {
    /* ignore */
  }
}

function fmtBalance(n) {
  return Number(n).toLocaleString('ru-RU') + ' ◈';
}

function updateGiftBadges(count) {
  const label = count > 0 ? 'Подарки · ' + count : 'Подарки';
  for (const badge of document.querySelectorAll('.gift-badge')) {
    badge.hidden = false;
    badge.textContent = label;
  }
}

function clearGiftBadge() {
  giftBadgeSeq += 1;
  updateGiftBadges(0);
}

async function loadGiftBadge() {
  const seq = ++giftBadgeSeq;
  try {
    const out = await api('GET', '/me/gifts/unseen-count', undefined, { redirectOn401: false });
    if (seq !== giftBadgeSeq) return;
    const count = out && typeof out.count === 'number' && out.count > 0 ? out.count : 0;
    updateGiftBadges(count);
  } catch {
    /* бейдж не критичен */
  }
}

function onNotificationsUpdated(e) {
  const detail = e?.detail;
  if (detail?.readAll === true) {
    clearGiftBadge();
  } else if (detail?.giftsUpdated === true || detail?.itemId !== undefined) {
    loadGiftBadge();
  }
}

async function logout() {
  try {
    await api('POST', '/auth/logout');
  } finally {
    location.href = '/login.html';
  }
}
