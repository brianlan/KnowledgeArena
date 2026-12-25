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

function subjectText(subject) {
  if (Object.hasOwn(zh, subject)) return zh[subject];
  let m = /^Classical unit (.+) (notes|glosses|original text|gloss term)$/.exec(subject);
  if (m) return '古诗文单元 ' + m[1] + ' ' + (Object.hasOwn(zh, m[2]) ? zh[m[2]] : m[2]);
  m = /^Classical comprehension (.+)$/.exec(subject);
  if (m) return '古诗文理解 ' + m[1];
  m = /^Classical gloss (.+)$/.exec(subject);
  if (m) return '古诗文释义' + (Object.hasOwn(zh, m[1]) ? zh[m[1]] : ' ' + m[1]);
  return subject;
}
function joinZh(subject, tail) {
  const label = subjectText(subject);
  return (/[A-Za-z0-9]$/.test(label) ? label + ' ' : label) + tail;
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
  m = /^Classical translation unit #(\d+) must be an object\.$/.exec(key);
  if (m) return '古诗文 translation 第 ' + m[1] + ' 项必须是对象。';
  m = /^Classical translation unit #(\d+) requires a string or integer id\.$/.exec(key);
  if (m) return '古诗文 translation 第 ' + m[1] + ' 项必须包含字符串或整数 id。';
  m = /^Classical translation unit #(\d+) requires a valid id\.$/.exec(key);
  if (m) return '古诗文 translation 第 ' + m[1] + ' 项的 id 无效。';
  m = /^Duplicate classical unit id: (.+)\.$/.exec(key);
  if (m) return '古诗文单元 id 重复：' + m[1] + '。';
  m = /^Classical unit (.+) requires non-empty original text\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 缺少原文 text。';
  m = /^Classical unit (.+) translation must be a string\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 的 translation 必须是字符串。';
  m = /^Classical unit (.+) note must be an object\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 的 note 必须是对象。';
  m = /^Classical unit (.+) gloss must be an object\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 的 gloss 必须是对象。';
  m = /^Classical unit (.+) gloss occurrence must be a positive integer\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 的 gloss occurrence 必须是正整数。';
  m = /^Classical unit (.+) paragraph must be an integer or string\.$/.exec(key);
  if (m) return '古诗文单元 ' + m[1] + ' 的 paragraph 必须是整数或字符串。';
  m = /^(.+) must be a list\.$/.exec(key);
  if (m) return joinZh(m[1], '必须是列表。');
  m = /^(.+) must not contain '___' blank placeholders\.$/.exec(key);
  if (m) return joinZh(m[1], '不能包含「___」填空占位符。');
  m = /^(.+) entries must be unit IDs\.$/.exec(key);
  if (m) return joinZh(m[1], '的元素必须是单元 ID。');
  m = /^(.+) references unknown unit id: (.+)\.$/.exec(key);
  if (m) return joinZh(m[1], '引用了不存在的单元 ID：' + m[2] + '。');
  m = /^Duplicate target key: (.+)$/.exec(key);
  if (m) return '子考点 key 重复：' + m[1];
  m = /^Not enough ready questions in scope \(need (\d+), found (\d+)\)\.$/.exec(key);
  if (m) return '所选范围内可用题目数量不足（需要 ' + m[1] + ' 题，当前 ' + m[2] + ' 题）。';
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
