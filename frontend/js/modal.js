let overlay = null;
let modal = null;
let active = null;

function ensure() {
  if (overlay !== null) return;
  overlay = document.createElement('div');
  overlay.className = 'overlay';
  overlay.inert = true;
  overlay.setAttribute('aria-hidden', 'true');
  modal = document.createElement('div');
  modal.className = 'modal';
  overlay.appendChild(modal);
  overlay.addEventListener('click', (e) => {
    if (active && active.dismissible && (e.target === overlay || e.target.closest('[data-modal-cancel]'))) {
      close();
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && active && active.dismissible) close();
  });
  document.body.appendChild(overlay);
}

export function openModal({ title, titleAnim = 'pop', body, actions, dismissible = true, onDismiss = null }) {
  ensure();
  if (active !== null) {
    const prev = active;
    active = null;
    if (prev.onDismiss) prev.onDismiss();
  }
  const session = { dismissible, onDismiss, settled: false };
  active = session;

  while (modal.firstChild) modal.firstChild.remove();
  modal.className = 'modal' + (titleAnim === 'shake' ? ' shake' : '');

  const titleEl = document.createElement('h2');
  titleEl.className = 'm-title' + (titleAnim === 'shake' ? ' anim-shake' : titleAnim === 'pop' ? ' anim-pop' : '');
  titleEl.textContent = title ?? '';
  modal.appendChild(titleEl);

  if (body) modal.appendChild(body);

  if (actions && actions.length) {
    const row = document.createElement('div');
    row.className = 'm-btnrow';
    const actionButtons = [];
    let busy = false;
    for (const action of actions) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-' + (action.kind || 'ghost');
      btn.textContent = action.label;
      actionButtons.push(btn);
      btn.addEventListener('click', async () => {
        if (busy || active !== session) return;
        const raw = action.onClick ? action.onClick() : undefined;
        const isPromise = raw !== null
          && (typeof raw === 'object' || typeof raw === 'function')
          && typeof raw.then === 'function';
        if (!isPromise) {
          if (active === session && raw !== false) {
            session.settled = true;
            close();
          }
          return;
        }
        busy = true;
        const prevDisabled = actionButtons.map((b) => b.disabled);
        for (const b of actionButtons) b.disabled = true;
        try {
          const proceed = await raw;
          if (active === session && proceed !== false) {
            session.settled = true;
            close();
          }
        } finally {
          busy = false;
          for (let i = 0; i < actionButtons.length; i++) {
            actionButtons[i].disabled = prevDisabled[i];
          }
        }
      });
      row.appendChild(btn);
    }
    modal.appendChild(row);
  }

  if (dismissible) {
    const xBtn = document.createElement('button');
    xBtn.type = 'button';
    xBtn.className = 'm-x';
    xBtn.textContent = '✕';
    xBtn.setAttribute('data-modal-cancel', '');
    xBtn.title = 'Закрыть';
    modal.appendChild(xBtn);
  }

  overlay.inert = false;
  overlay.setAttribute('aria-hidden', 'false');
  overlay.classList.add('open');
  const first = modal.querySelector('button');
  if (first) first.focus();
  return () => {
    if (active === session) close();
  };
}

export function close() {
  if (overlay === null) return;
  const prev = active;
  if (document.activeElement && overlay.contains(document.activeElement)) {
    document.activeElement.blur();
  }
  overlay.classList.remove('open');
  overlay.inert = true;
  overlay.setAttribute('aria-hidden', 'true');
  active = null;
  if (modal !== null) modal.replaceChildren();
  if (prev && !prev.settled && prev.onDismiss) prev.onDismiss();
}

export function confirmModal(title, text, okLabel, kind = 'gold', opts = {}) {
  const body = document.createElement('p');
  body.className = 'm-text';
  body.textContent = text;
  return new Promise((resolve) => {
    let resolved = false;
    const finish = (val) => {
      if (resolved) return;
      resolved = true;
      resolve(val);
    };
    const closeHandle = openModal({
      title,
      titleAnim: 'none',
      body,
      dismissible: true,
      onDismiss: () => finish(false),
      actions: [
        { label: 'Отмена', kind: 'ghost', onClick: () => finish(false) },
        { label: okLabel, kind, onClick: () => finish(true) },
      ],
    });
    if (opts && typeof opts.onHandle === 'function') {
      opts.onHandle(closeHandle);
    }
  });
}
