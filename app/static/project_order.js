(() => {
  const list = document.getElementById('plist');
  const toggle = document.getElementById('enable-queue');
  const helpButton = document.getElementById('queue-help-button');
  const help = helpButton.closest('.queue-help');
  const status = document.getElementById('home-queue-status');
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const items = () => [...list.querySelectorAll('[data-sort-item]')];
  const key = row => row.dataset.sortItem || null;
  const order = () => items().map(key);
  const same = (a, b) => a.length === b.length && a.every((value, i) => value === b[i]);
  let saved = JSON.parse(document.getElementById('home-queue-state').textContent);
  let pending, drag, suppressClick = false, saving = false, revision = 0;

  function renderStatus() {
    const queued = order().indexOf(null);
    const next = saved.next_start;
    const when = next && new Date(next.estimated_start * 1000).toLocaleString(
      undefined, { weekday: 'short', hour: 'numeric', minute: '2-digit' });
    let message = queued ? queued + ' queued' : 'Drag projects above the line to queue them';
    if (toggle.checked && next) {
      message += next.due ? ' · ' + next.label + ' ready' : ' · ' + next.label + ' estimated start ' + when;
    }
    if (status.textContent !== message) status.textContent = message;
  }

  function apply(next) {
    const rows = new Map(items().map(row => [key(row), row]));
    if (next.order.length !== rows.size || next.order.some(id => !rows.has(id))) return false;
    if (!same(order(), next.order)) {
      for (const id of next.order) list.append(rows.get(id));
    }
    saved = next;
    toggle.checked = saved.enabled;
    renderStatus();
    return true;
  }

  async function refresh(force = false) {
    if (pending || drag || saving) return;
    const requested = revision;
    try {
      const response = await fetch('/api/queue', { cache: 'no-store' });
      if (!response.ok) return;
      const next = await response.json();
      if (!pending && !drag && !saving && revision === requested && !apply(next) && force) location.reload();
    } catch {
      // A polling failure leaves the last known order on screen.
    }
  }

  async function save(change) {
    if (saving) return;
    saving = true;
    revision += 1;
    toggle.disabled = true;
    try {
      if (!apply(await post('/api/queue', change))) location.reload();
    } catch (error) {
      apply(saved);
      toast(error.message);
      saving = false;
      await refresh(true);
    } finally {
      toggle.disabled = false;
      saving = false;
    }
  }

  function move(row, before) {
    if (row === before || row.nextElementSibling === before) return;
    const others = items().filter(other => other !== row);
    const positions = others.map(other => other.offsetTop);
    list.insertBefore(row, before);
    if (!reduceMotion.matches) {
      others.forEach((other, i) => {
        const delta = positions[i] - other.offsetTop;
        if (delta) {
          other.getAnimations().forEach(animation => animation.cancel());
          other.animate([{ transform: 'translateY(' + delta + 'px)' }, { transform: 'none' }],
            { duration: 175, easing: 'ease-out' });
        }
      });
    }
    renderStatus();
  }

  function trackDrag() {
    if (!drag) return;
    const { row, ghost, y, offset } = drag;
    const edge = 55;
    if (y < edge) window.scrollBy(0, Math.max(-16, (y - edge) / 3));
    if (y > window.innerHeight - edge) window.scrollBy(0, Math.min(16, (y - window.innerHeight + edge) / 3));
    const rect = list.getBoundingClientRect();
    ghost.style.transform = 'translate(' + rect.left + 'px,' + (y - offset) + 'px)';
    const center = y - offset + row.offsetHeight / 2 - rect.top;
    const before = items().find(other => other !== row && center < other.offsetTop + other.offsetHeight / 2);
    move(row, before || null);
    drag.frame = requestAnimationFrame(trackDrag);
  }

  function endDrag(commit) {
    if (!drag) return;
    const { row, ghost, handle, pointerId, frame } = drag;
    drag = null;
    cancelAnimationFrame(frame);
    ghost.remove();
    row.classList.remove('sort-gap');
    list.classList.remove('is-sorting');
    toggle.disabled = false;
    if (list.hasPointerCapture(pointerId)) list.releasePointerCapture(pointerId);
    handle?.focus({ preventScroll: true });
    if (!commit) apply(saved);
    else if (!same(order(), saved.order)) save({ order: order(), expected: saved.order });
  }

  toggle.addEventListener('change', () => {
    renderStatus();
    save({ enabled: toggle.checked });
  });

  function liftRow(event) {
    const { row, handle, y } = pending;
    pending = null;
    const rect = row.getBoundingClientRect();
    const ghost = row.cloneNode(true);
    ghost.classList.add('project-lift');
    ghost.setAttribute('aria-hidden', 'true');
    ghost.inert = true;
    ghost.style.width = rect.width + 'px';
    ghost.style.transform = 'translate(' + rect.left + 'px,' + rect.top + 'px)';
    document.body.append(ghost);
    row.classList.add('sort-gap');
    list.classList.add('is-sorting');
    toggle.disabled = true;
    list.setPointerCapture(event.pointerId);
    suppressClick = true;
    drag = { row, ghost, handle, pointerId: event.pointerId, y: event.clientY, offset: y - rect.top };
    drag.frame = requestAnimationFrame(trackDrag);
  }

  list.addEventListener('pointerdown', event => {
    if (event.button !== 0 || !event.isPrimary || drag) return;
    suppressClick = false;
    if (saving) return;
    const row = event.target.closest('.prow[data-sort-item]');
    const handle = event.target.closest('.sort-grip');
    if (!row || (!handle && (event.pointerType === 'touch' || event.target.closest('button')))) return;
    pending = { row, handle, pointerId: event.pointerId, x: event.clientX, y: event.clientY };
  });

  list.addEventListener('dragstart', event => {
    // A project link is a row drag target rather than a native URL drag.
    if (event.target.closest('.prow[data-sort-item]')) event.preventDefault();
  });
  list.addEventListener('click', event => {
    if (!suppressClick || event.detail === 0) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);

  window.addEventListener('pointermove', event => {
    if (pending?.pointerId === event.pointerId
        && Math.hypot(event.clientX - pending.x, event.clientY - pending.y) >= 6) liftRow(event);
    if (drag?.pointerId === event.pointerId) drag.y = event.clientY;
  });
  window.addEventListener('pointerup', event => {
    if (pending?.pointerId === event.pointerId) pending = null;
    if (drag?.pointerId !== event.pointerId) return;
    drag.y = event.clientY;
    cancelAnimationFrame(drag.frame);
    trackDrag();
    endDrag(true);
  });
  window.addEventListener('pointercancel', event => {
    if (pending?.pointerId === event.pointerId) pending = null;
    if (drag?.pointerId === event.pointerId) endDrag(false);
  });
  list.addEventListener('lostpointercapture', event => {
    if (event.target === list && drag?.pointerId === event.pointerId) endDrag(false);
  });

  list.addEventListener('keydown', event => {
    const handle = event.target.closest('.sort-grip');
    if (!handle || saving || drag || !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
    event.preventDefault();
    const row = handle.closest('[data-sort-item]');
    const direction = event.key === 'ArrowUp' ? -1 : 1;
    const rows = items();
    const other = rows[rows.indexOf(row) + direction];
    if (!other) return;
    move(row, direction < 0 ? other : other.nextElementSibling);
    handle.focus({ preventScroll: true });
    save({ order: order(), expected: saved.order });
  });
  helpButton.addEventListener('click', () => {
    help.classList.remove('tooltip-dismissed');
    helpButton.focus();
  });
  for (const event of ['pointerenter', 'focusin']) {
    help.addEventListener(event, () => help.classList.remove('tooltip-dismissed'));
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    pending = null;
    if (drag) endDrag(false);
    if (help.matches(':hover, :focus-within')) help.classList.add('tooltip-dismissed');
  });

  renderStatus();
  setInterval(refresh, 30000);
})();
