import { zh } from './zh.js';

export const esc = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]
  );

const cookieName = 'arena_language';
export function guestLanguage() {
  return document.cookie.split('; ').includes(cookieName + '=en') ? 'en' : 'zh-CN';
}
export function rememberLanguage(language) {
  document.cookie =
    cookieName +
    '=' +
    language +
    '; Path=/; Max-Age=31536000; SameSite=Lax' +
    (location.protocol === 'https:' ? '; Secure' : '');
}

// The API and stored job errors also contain formatted English messages from earlier releases.
function systemText(key) {
  if (Object.hasOwn(zh, key)) return zh[key];
  let m = /^Row (\d+): (.+)$/.exec(key);
  if (m) return '第 ' + m[1] + ' 行：' + systemText(m[2]);
  m = /^Invalid (.+)\.$/.exec(key);
  if (m && Object.hasOwn(zh, m[1])) return zh[m[1]] + '无效。';
  m = /^Enter a valid (.+) \(up to (\d+) characters\)\.$/.exec(key);
  if (m && Object.hasOwn(zh, m[1])) return '请输入有效的' + zh[m[1]] + '（最多 ' + m[2] + ' 个字符）。';
  m = /^The (card|voice) provider returned HTTP (\d+)\.$/.exec(key);
  if (m) return zh[m[1]] + '服务返回 HTTP ' + m[2] + '。';
  m = /^Request failed \((\d+)\)\. Please try again\.$/.exec(key);
  if (m) return '请求失败（' + m[1] + '），请重试。';
  return key;
}
export function text(key, args = {}) {
  const template = document.documentElement.lang === 'en' ? key : systemText(key);
  return template.replace(/\{(\w+)\}/g, (literal, name) => args[name] ?? literal);
}
function argsAttr(args) {
  return args ? ' data-args="' + esc(JSON.stringify(args)) + '"' : '';
}
// Only explicitly marked system labels are translated. Their parameters are plain display values.
export function msg(key, args) {
  return '<span data-msg="' + esc(key) + '"' + argsAttr(args) + '></span>';
}
export function aria(key, args) {
  return 'data-msg-aria="' + esc(key) + '"' + argsAttr(args);
}
export function setMessage(el, key, args) {
  el.dataset.msg = key;
  if (args) el.dataset.args = JSON.stringify(args);
  else delete el.dataset.args;
  el.textContent = text(key, args);
}
export function dateLabel(value, format) {
  return '<time datetime="' + esc(value) + '" data-format="' + format + '"></time>';
}
export function localize(root) {
  for (const el of root.querySelectorAll('[data-msg], [data-msg-aria], time[data-format]')) {
    const args = el.dataset.args ? JSON.parse(el.dataset.args) : {};
    if (el.hasAttribute('data-msg')) {
      const key = el.dataset.msg || el.textContent;
      setMessage(el, key, el.dataset.args ? args : undefined);
    }
    if (el.dataset.msgAria) el.setAttribute('aria-label', text(el.dataset.msgAria, args));
    if (el.matches('time[data-format]')) {
      const lang = document.documentElement.lang;
      el.textContent =
        el.dataset.format === 'weekday'
          ? new Date(el.dateTime + 'T12:00:00').toLocaleDateString(lang, { weekday: 'short' })
          : new Date(el.dateTime).toLocaleString(lang);
    }
  }
}
export function render(el, html) {
  el.innerHTML = html;
  localize(el);
}
export function updateTitle() {
  const title = document.querySelector('main h1')?.textContent;
  document.title = title ? title + ' · KnowledgeArena' : 'KnowledgeArena';
}
export function useLanguage(language) {
  document.documentElement.lang = language === 'en' ? 'en' : 'zh-CN';
  localize(document);
  const picker = document.querySelector('#language');
  if (picker) picker.value = document.documentElement.lang;
  updateTitle();
}
