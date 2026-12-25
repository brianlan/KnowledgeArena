import { esc, aria, msg, setMessage, localize, guestLanguage, useLanguage } from './i18n.js';
export { esc };
export const main = document.querySelector('#main');
export const state = { user: null };
export const go = (path) => {
  location.hash = path;
};
export function notify(message, args) {
  const el = document.querySelector('#notice');
  setMessage(el, message, args);
  el.hidden = false;
  clearTimeout(notify.timer);
  notify.timer = setTimeout(() => (el.hidden = true), 6500);
}
export async function api(path, body, signal) {
  const opts = { credentials: 'same-origin', headers: {}, signal };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers['X-CSRFToken'] =
      document.cookie
        .split('; ')
        .find((c) => c.startsWith('csrftoken='))
        ?.slice(10) || '';
    if (body instanceof FormData) opts.body = body;
    else {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
  }
  const res = await fetch('/api/' + path, opts).catch(() => {
    throw Error('Cannot reach the server. Please try again.');
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401 && path !== 'login') {
      state.user = null;
      useLanguage(guestLanguage());
      go('login');
    }
    throw Error(data.error || 'Request failed (' + res.status + '). Please try again.');
  }
  return data;
}
export function scopePicker(collections) {
  if (!collections.length)
    return '<p class="muted" data-msg>Your administrator can add collections in Manage.</p>';
  return (
    '<fieldset class="scope"><legend data-msg>Collections</legend><button type="button" class="link all-collections" data-msg>Clear selection</button>' +
    collections
      .map(
        (c) =>
          `<div class="scope-collection" data-collection="${c.id}"><label class="check"><input type="checkbox" name="collections" value="${c.id}" checked><span>${esc(c.name)}</span><small>${msg('{count} ready', { count: c.ready })}</small></label><details class="scope-items" data-collection="${c.id}"><summary data-msg>Narrow items</summary><div class="scope-item-list" data-loaded="0"><p class="muted" data-msg>Loading…</p></div></details></div>`
      )
      .join('') +
    '</fieldset>'
  );
}
export const selected = (form) => new FormData(form).getAll('collections').map(Number);
function renderScopeItems(container, items, chosenSet = null) {
  if (!items.length) {
    container.innerHTML = '<p class="muted" data-msg>No items in this collection.</p>';
    container.dataset.loaded = '1';
    localize(container);
    return;
  }
  container.innerHTML = items
    .map((item) => {
      const checked = chosenSet ? chosenSet.has(item.id) : true;
      const label = item.title || item.source_id || '#' + item.id;
      return `<label class="check scope-item"><input type="checkbox" name="items" value="${item.id}" data-collection="${item.collection}"${checked ? ' checked' : ''}><span>${esc(label)}</span><small>${msg('{ready}/{total} ready', { ready: item.ready_count, total: item.target_count })}</small></label>`;
    })
    .join('');
  container.dataset.loaded = '1';
  localize(container);
}
export function bindScopePicker(form) {
  if (!form) {
    return {
      preselectItem: async () => false,
      payload: async () => ({ collections: [] })
    };
  }
  const detailsList = [...form.querySelectorAll('details.scope-items')];
  const loadSeq = new Map();
  let pinnedItemId = null;
  let failedPreselect = false;
  let preselectSeq = 0;

  const syncToggleLabel = () => {
    const fieldset = form.querySelector('fieldset.scope');
    const btn = fieldset?.querySelector('.all-collections');
    if (btn) {
      setMessage(
        btn,
        fieldset.querySelector('input[name="collections"]:not(:checked)')
          ? 'Select all'
          : 'Clear selection'
      );
    }
  };
  const clearPin = () => {
    pinnedItemId = null;
    failedPreselect = false;
  };
  form.addEventListener('change', (e) => {
    if (e.target.matches('input[name="collections"], input[name="items"]')) clearPin();
  });
  form.querySelector('.all-collections')?.addEventListener('click', clearPin);

  const loadCollection = async (details) => {
    const colId = details.dataset.collection;
    const list = details.querySelector('.scope-item-list');
    if (list.dataset.loaded === '1' || list.dataset.loading === '1') return;
    const seq = (loadSeq.get(colId) || 0) + 1;
    loadSeq.set(colId, seq);
    list.dataset.loading = '1';
    try {
      const data = await api('scope/items?collection=' + colId);
      if (loadSeq.get(colId) !== seq) return;
      renderScopeItems(list, data.items || []);
    } catch (err) {
      if (loadSeq.get(colId) !== seq) return;
      list.innerHTML = `<p class="muted">${msg(err.message)}</p>`;
      localize(list);
    } finally {
      if (loadSeq.get(colId) === seq) delete list.dataset.loading;
    }
  };
  for (const details of detailsList) {
    details.addEventListener('toggle', () => {
      if (details.open) loadCollection(details);
    });
  }
  return {
    async preselectItem(itemId) {
      const token = ++preselectSeq;
      for (const details of detailsList) {
        const colId = details.dataset.collection;
        loadSeq.set(colId, (loadSeq.get(colId) || 0) + 1);
      }
      let data;
      try {
        data = await api('scope/items');
      } catch (err) {
        if (preselectSeq !== token) return false;
        pinnedItemId = null;
        failedPreselect = true;
        form.querySelectorAll('input[name="collections"]').forEach((box) => {
          box.checked = false;
        });
        syncToggleLabel();
        notify(err.message);
        return false;
      }
      if (preselectSeq !== token) return false;
      const target = (data.items || []).find((x) => x.id === itemId);
      if (!target) {
        pinnedItemId = null;
        failedPreselect = true;
        form.querySelectorAll('input[name="collections"]').forEach((box) => {
          box.checked = false;
        });
        syncToggleLabel();
        notify('Item not found.');
        return false;
      }
      const colId = String(target.collection);
      pinnedItemId = itemId;
      failedPreselect = false;
      loadSeq.set(colId, (loadSeq.get(colId) || 0) + 1);
      form.querySelectorAll('input[name="collections"]').forEach((box) => {
        box.checked = box.value === colId;
      });
      syncToggleLabel();
      const details = form.querySelector(`details.scope-items[data-collection="${colId}"]`);
      if (details) {
        const list = details.querySelector('.scope-item-list');
        delete list.dataset.loading;
        const colItems = (data.items || []).filter((x) => String(x.collection) === colId);
        renderScopeItems(list, colItems, new Set([itemId]));
        details.open = true;
      }
      return true;
    },
    async payload() {
      if (failedPreselect) throw Error('Item not found.');
      const cols = selected(form);
      if (pinnedItemId !== null) return { collections: cols, items: [pinnedItemId] };
      const colSet = new Set(cols.map(String));
      const narrowed = [];
      let anyNarrowed = false;
      for (const colId of colSet) {
        const details = form.querySelector(`details.scope-items[data-collection="${colId}"]`);
        const list = details?.querySelector('.scope-item-list');
        if (list?.dataset.loaded === '1') {
          const boxes = [...list.querySelectorAll('input[name="items"]')];
          const checkedBoxes = boxes.filter((b) => b.checked);
          if (boxes.length && checkedBoxes.length < boxes.length) anyNarrowed = true;
          narrowed.push({ colId, loaded: true, checkedBoxes });
        } else {
          narrowed.push({ colId, loaded: false, details });
        }
      }
      if (!anyNarrowed) return { collections: cols };
      const items = [];
      for (const entry of narrowed) {
        if (entry.loaded) {
          for (const b of entry.checkedBoxes) items.push(Number(b.value));
        } else if (entry.details) {
          const data = await api('scope/items?collection=' + entry.colId);
          for (const item of data.items || []) items.push(item.id);
        }
      }
      if (!items.length) throw Error('Select at least one item.');
      return { collections: cols, items };
    }
  };
}
export const field = (label, body) =>
  `<label class="field"><span data-msg>${esc(label)}</span>${body}</label>`;
export const heading = (name, aside = '') =>
  `<div class="page-head"><h1 data-msg>${esc(name)}</h1>${aside}</div>`;
export const empty = (text) => `<p class="empty" data-msg>${esc(text)}</p>`;
export function kind(value, genre = '') {
  if (value === 'classical') {
    if (genre === 'poem' || genre === '古诗词') return msg('Classical poem');
    if (genre === 'prose' || genre === '文言文') return msg('Classical prose');
    return msg('Classical');
  }
  return msg(value === 'passage' ? 'Passage' : 'Knowledge');
}
const DIMENSION_LABELS = {
  gloss: 'Gloss',
  unit_translation: 'Translation',
  note: 'Annotation',
  key_detail: 'Key detail',
  theme: 'Theme',
  character: 'Character',
  misconception: 'Misconception',
  recitation: 'Recitation',
  attribution: 'Attribution',
  core: 'Core focus'
};
export const dimensionLabel = (value) =>
  DIMENSION_LABELS[value] ? msg(DIMENSION_LABELS[value]) : esc(value || '');
export const formatLabel = (value) => msg(value === 'open_qa' ? 'Open Q&A' : 'Fill-in blank');
export const blank = (text) =>
  esc(text)
    .split(/_{3,}/)
    .map(
      (piece, i) => (i ? `<span class="blank" ${aria('Blank {n}', { n: i })}>&nbsp;</span>` : '') + piece
    )
    .join('');
export const promptHtml = (card) =>
  (card?.format || 'cloze') === 'open_qa' ? esc(card?.prompt || '') : blank(card?.prompt || '');
export function back(content, units = []) {
  if ((content?.format || 'cloze') === 'open_qa') {
    const verdict = units[0] ? ` <small class="unit-pill">${msg(units[0])}</small>` : '';
    const points =
      Array.isArray(content.key_points) && content.key_points.length
        ? `<h3 data-msg>Key points</h3><ul class="key-points">${content.key_points.map((pt) => `<li>${esc(pt)}</li>`).join('')}</ul>`
        : '';
    return `<div class="answers open-qa-back"><h3 data-msg>Reference answer</h3><p class="source open-qa-ref">${esc(content.reference ?? '')}${verdict}</p>${points}<h3 data-msg>Explanation</h3><p class="source">${esc(content.explanation ?? '')}</p></div>`;
  }
  return `<div class="answers"><h3 data-msg>Answers</h3><ol>${(content?.answers || []).map((a, i) => `<li>${esc(a)} ${units[i] ? `<small class="unit-pill">${msg(units[i])}</small>` : ''}</li>`).join('')}</ol><h3 data-msg>Explanation</h3><p class="source">${esc(content?.explanation ?? '')}</p></div>`;
}
export function listen(element, event, fn, available = () => true) {
  element?.addEventListener(event, async (e) => {
    e.preventDefault();
    if (element.dataset.busy) return;
    element.dataset.busy = '1';
    const button = event === 'submit' ? e.submitter : element;
    if (button && 'disabled' in button) button.disabled = true;
    try {
      await fn(e);
    } catch (err) {
      notify(err.message);
    } finally {
      delete element.dataset.busy;
      if (button && 'disabled' in button && available()) button.disabled = false;
    }
  });
}
export const action = (selector, fn, root = main, available) =>
  listen(root.querySelector(selector), 'click', fn, available);
export const formAction = (selector, fn, root = main) =>
  listen(root.querySelector(selector), 'submit', fn);
document.addEventListener('click', (e) => {
  const btn = e.target.closest('.all-collections');
  if (btn) {
    const boxes = [...btn.closest('fieldset').querySelectorAll('input[name="collections"]')];
    const check = boxes.some((x) => !x.checked);
    boxes.forEach((x) => (x.checked = check));
    setMessage(btn, check ? 'Clear selection' : 'Select all');
  }
});
document.addEventListener('change', (e) => {
  if (e.target.matches('.scope input[name="collections"]')) {
    const fieldset = e.target.closest('fieldset');
    setMessage(
      fieldset.querySelector('.all-collections'),
      fieldset.querySelector('input[name="collections"]:not(:checked)')
        ? 'Select all'
        : 'Clear selection'
    );
  }
});

// The browser chrome can use a different language than the selected account.
const invalidForms = new WeakSet();
document.addEventListener(
  'invalid',
  (event) => {
    const el = event.target;
    if (!el.form) return;
    event.preventDefault();
    if (invalidForms.has(el.form)) return;
    invalidForms.add(el.form);
    queueMicrotask(() => invalidForms.delete(el.form));
    const v = el.validity;
    let key = 'Enter a valid value.',
      args;
    if (v.valueMissing) key = 'Please complete this field.';
    else if (v.tooShort) {
      key = 'Enter at least {n} characters.';
      args = { n: el.minLength };
    } else if (v.tooLong) {
      key = 'Use at most {n} characters.';
      args = { n: el.maxLength };
    } else if (v.rangeUnderflow) {
      key = 'Enter a number of at least {n}.';
      args = { n: el.min };
    } else if (v.rangeOverflow) {
      key = 'Enter a number no greater than {n}.';
      args = { n: el.max };
    }
    el.focus();
    notify(key, args);
  },
  true
);
