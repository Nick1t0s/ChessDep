// Единое состояние уведомлений по ID для поповера (notification-center.js),
// страницы (/notifications.html) и общих кнопок действий (notification-actions.js).

let mutationRev = 0;
let lastReadAllRev = 0;
let readAllBusy = false;
let unreadCount = 0;
let unreadInitialized = false;
const itemsById = new Map();
const busyReadIds = new Set();
const busyActionIds = new Set();

function cloneActions(arr) {
  return Array.isArray(arr) ? [...arr] : [];
}

function getOrCreateRecord(item) {
  if (!item || item.id === undefined || item.id === null) return null;
  let rec = itemsById.get(item.id);
  if (!rec) {
    rec = {
      id: item.id,
      read: Boolean(item.read),
      action_state: item.action_state ?? null,
      allowed_actions: cloneActions(item.allowed_actions),
      game_id: item.game_id ?? (item.data && item.data.game_id) ?? null,
      readRev: 0,
      actionRev: 0,
    };
    itemsById.set(item.id, rec);
  }
  return rec;
}

export function getMutationRev() {
  return mutationRev;
}

export function getUnreadCount() {
  return unreadCount;
}

export function isUnreadInitialized() {
  return unreadInitialized;
}

export function isReadAllBusy() {
  return readAllBusy;
}

export function setReadAllBusy(busy) {
  const next = Boolean(busy);
  if (readAllBusy === next) return;
  readAllBusy = next;
  window.dispatchEvent(
    new CustomEvent('chessdep:notifications-read-all-busy', {
      detail: { busy: readAllBusy },
    }),
  );
}

export function isNotificationBusy(id) {
  return busyReadIds.has(id) || busyActionIds.has(id);
}

export function setNotificationBusy(id, kind, busy) {
  const set = kind === 'action' ? busyActionIds : busyReadIds;
  const wasBusy = isNotificationBusy(id);
  if (busy) set.add(id);
  else set.delete(id);
  const nowBusy = isNotificationBusy(id);
  if (wasBusy !== nowBusy) {
    window.dispatchEvent(
      new CustomEvent('chessdep:notifications-busy', {
        detail: { itemId: id, busy: nowBusy },
      }),
    );
  }
}

export function registerNotificationItem(item) {
  return getOrCreateRecord(item);
}

export function applyLocalOverrides(item) {
  if (!item || item.id === undefined || item.id === null) return item;
  const rec = itemsById.get(item.id);
  if (!rec) return item;
  const merged = { ...item };
  if (rec.readRev > 0 && rec.read) {
    merged.read = true;
  }
  if (rec.actionRev > 0) {
    merged.action_state = rec.action_state;
    merged.allowed_actions = cloneActions(rec.allowed_actions);
    if (rec.game_id !== null && rec.game_id !== undefined) {
      merged.game_id = rec.game_id;
    }
  }
  return merged;
}

export function mergeServerItem(item, startRev) {
  if (!item || item.id === undefined || item.id === null) return item;
  const rec = getOrCreateRecord(item);
  const merged = { ...item };

  if (lastReadAllRev > startRev) {
    rec.read = true;
    rec.readRev = Math.max(rec.readRev, lastReadAllRev);
    merged.read = true;
  } else if (rec.readRev > startRev && rec.read) {
    merged.read = true;
  } else {
    rec.read = Boolean(item.read);
  }

  if (rec.actionRev > startRev) {
    merged.action_state = rec.action_state;
    merged.allowed_actions = cloneActions(rec.allowed_actions);
    if (rec.game_id !== null && rec.game_id !== undefined) {
      merged.game_id = rec.game_id;
    }
  } else {
    rec.action_state = item.action_state ?? null;
    rec.allowed_actions = cloneActions(item.allowed_actions);
    const gid = item.game_id ?? (item.data && item.data.game_id) ?? null;
    rec.game_id = gid;
    merged.game_id = gid;
  }

  return merged;
}

export function syncUnreadFromServer(count, startRev) {
  if (startRev !== mutationRev) return false;
  if (typeof count !== 'number' || Number.isNaN(count)) return false;
  unreadCount = Math.max(0, count);
  unreadInitialized = true;
  return true;
}

export function commitNotificationRead(item, { serverCount } = {}) {
  const id = typeof item === 'object' && item !== null ? item.id : item;
  const rec = typeof item === 'object' && item !== null
    ? getOrCreateRecord(item)
    : (itemsById.get(id) || getOrCreateRecord({ id, read: true }));
  const wasUnread = rec ? !rec.read : false;
  mutationRev += 1;
  if (rec) {
    rec.read = true;
    rec.readRev = mutationRev;
  }
  if (typeof serverCount === 'number' && !Number.isNaN(serverCount)) {
    unreadCount = Math.max(0, serverCount);
    unreadInitialized = true;
  } else if (wasUnread) {
    unreadCount = Math.max(0, unreadCount - 1);
    unreadInitialized = true;
  }
  return {
    itemId: id,
    read: true,
    count: unreadCount,
    rev: mutationRev,
    transitionedToRead: wasUnread,
  };
}

export function commitNotificationAction(item, { action_state, allowed_actions = [], game_id = null, serverCount } = {}) {
  const id = typeof item === 'object' && item !== null ? item.id : item;
  const rec = typeof item === 'object' && item !== null
    ? getOrCreateRecord(item)
    : (itemsById.get(id) || getOrCreateRecord({ id, read: true }));
  const wasUnread = rec ? !rec.read : false;
  const actionsCopy = cloneActions(allowed_actions);
  mutationRev += 1;
  if (rec) {
    rec.read = true;
    rec.readRev = mutationRev;
    rec.action_state = action_state;
    rec.allowed_actions = actionsCopy;
    rec.actionRev = mutationRev;
    if (game_id !== null && game_id !== undefined) {
      rec.game_id = game_id;
    }
  }
  if (typeof serverCount === 'number' && !Number.isNaN(serverCount)) {
    unreadCount = Math.max(0, serverCount);
    unreadInitialized = true;
  } else if (wasUnread) {
    unreadCount = Math.max(0, unreadCount - 1);
    unreadInitialized = true;
  }
  return {
    itemId: id,
    read: true,
    action_state,
    allowed_actions: cloneActions(actionsCopy),
    game_id: (rec && rec.game_id) ?? game_id ?? null,
    count: unreadCount,
    rev: mutationRev,
    transitionedToRead: wasUnread,
  };
}

export function commitNotificationReadAll(itemIds = []) {
  mutationRev += 1;
  lastReadAllRev = mutationRev;
  for (const rec of itemsById.values()) {
    rec.read = true;
    rec.readRev = mutationRev;
  }
  for (const id of itemIds) {
    const rec = itemsById.get(id) || getOrCreateRecord({ id, read: true });
    if (rec) {
      rec.read = true;
      rec.readRev = mutationRev;
    }
  }
  unreadCount = 0;
  unreadInitialized = true;
  return {
    readAll: true,
    count: 0,
    rev: mutationRev,
  };
}
