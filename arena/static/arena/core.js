import { esc, aria, msg, setMessage, guestLanguage, useLanguage } from './i18n.js';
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
          `<label class="check"><input type="checkbox" name="collections" value="${c.id}" checked><span>${esc(c.name)}</span><small>${msg('{count} ready', { count: c.ready })}</small></label>`
      )
      .join('') +
    '</fieldset>'
  );
}
export const selected = (form) => new FormData(form).getAll('collections').map(Number);
export const field = (label, body) =>
  `<label class="field"><span data-msg>${esc(label)}</span>${body}</label>`;
export const heading = (name, aside = '') =>
  `<div class="page-head"><h1 data-msg>${esc(name)}</h1>${aside}</div>`;
export const empty = (text) => `<p class="empty" data-msg>${esc(text)}</p>`;
export const kind = (value) => msg(value === 'passage' ? 'Passage' : 'Knowledge');
export const blank = (text) =>
  esc(text)
    .split(/_{3,}/)
    .map(
      (piece, i) => (i ? `<span class="blank" ${aria('Blank {n}', { n: i })}>&nbsp;</span>` : '') + piece
    )
    .join('');
export function back(content, units = []) {
  return `<div class="answers"><h3 data-msg>Answers</h3><ol>${content.answers.map((a, i) => `<li>${esc(a)} ${units[i] ? `<small>${msg(units[i])}</small>` : ''}</li>`).join('')}</ol><h3 data-msg>Explanation</h3><p class="source">${esc(content.explanation)}</p></div>`;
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
export const formAction = (selector, fn, root = main, available) =>
  listen(root.querySelector(selector), 'submit', fn, available);
document.addEventListener('click', (e) => {
  const btn = e.target.closest('.all-collections');
  if (btn) {
    const boxes = [...btn.closest('fieldset').querySelectorAll('input')];
    const check = boxes.some((x) => !x.checked);
    boxes.forEach((x) => (x.checked = check));
    setMessage(btn, check ? 'Clear selection' : 'Select all');
  }
});
document.addEventListener('change', (e) => {
  if (e.target.matches('.scope input')) {
    const fieldset = e.target.closest('fieldset');
    setMessage(
      fieldset.querySelector('.all-collections'),
      fieldset.querySelector('input:not(:checked)') ? 'Select all' : 'Clear selection'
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
