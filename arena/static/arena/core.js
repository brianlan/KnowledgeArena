export const main = document.querySelector('#main');
export const state = { user: null };
export const esc = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]
  );
export const go = (path) => {
  location.hash = path;
};
export function notify(message) {
  const el = document.querySelector('#notice');
  el.textContent = message;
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
  const res = await fetch('/api/' + path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401 && path !== 'login') {
      state.user = null;
      go('login');
    }
    throw Error(data.error || 'Request failed (' + res.status + '). Please try again.');
  }
  return data;
}
export function scopePicker(collections) {
  if (!collections.length)
    return '<p class="muted">Your administrator can add collections in Manage.</p>';
  return (
    '<fieldset class="scope"><legend>Collections</legend><button type="button" class="link all-collections">Clear selection</button>' +
    collections
      .map(
        (c) =>
          `<label class="check"><input type="checkbox" name="collections" value="${c.id}" checked><span>${esc(c.name)}</span><small>${c.ready} ready</small></label>`
      )
      .join('') +
    '</fieldset>'
  );
}
export const selected = (form) => new FormData(form).getAll('collections').map(Number);
export const field = (label, body) => `<label class="field"><span>${label}</span>${body}</label>`;
export const heading = (name, aside = '') => `<div class="page-head"><h1>${name}</h1>${aside}</div>`;
export const empty = (text) => `<p class="empty">${text}</p>`;
export const kind = (value) => (value === 'passage' ? 'Passage' : 'Knowledge');
export const blank = (text) =>
  esc(text)
    .split(/_{3,}/)
    .map((piece, i) => (i ? `<span class="blank" aria-label="Blank ${i}">&nbsp;</span>` : '') + piece)
    .join('');
export function back(content, units = []) {
  return `<div class="answers"><h3>Answers</h3><ol>${content.answers.map((a, i) => `<li>${esc(a)} ${units[i] ? `<small>${esc(units[i])}</small>` : ''}</li>`).join('')}</ol><h3>Explanation</h3><p class="source">${esc(content.explanation)}</p></div>`;
}
export function listen(element, event, fn) {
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
      if (button && 'disabled' in button) button.disabled = false;
    }
  });
}
export const action = (selector, fn, root = main) => listen(root.querySelector(selector), 'click', fn);
export const formAction = (selector, fn, root = main) =>
  listen(root.querySelector(selector), 'submit', fn);
document.addEventListener('click', (e) => {
  const btn = e.target.closest('.all-collections');
  if (btn) {
    const boxes = [...btn.closest('fieldset').querySelectorAll('input')];
    const check = boxes.some((x) => !x.checked);
    boxes.forEach((x) => (x.checked = check));
    btn.textContent = check ? 'Clear selection' : 'Select all';
  }
});
document.addEventListener('change', (e) => {
  if (e.target.matches('.scope input')) {
    const fieldset = e.target.closest('fieldset');
    fieldset.querySelector('.all-collections').textContent = fieldset.querySelector(
      'input:not(:checked)'
    )
      ? 'Select all'
      : 'Clear selection';
  }
});
