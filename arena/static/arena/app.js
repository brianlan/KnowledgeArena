import { api, state, main, esc, go, heading, empty, field, formAction, action, notify } from './core.js';
import { studySetup, practice } from './study.js';
import { arena, room } from './arena.js';
import { library, admin, feedbackAdmin } from './admin.js';

import {
  render,
  msg,
  dateLabel,
  updateTitle,
  useLanguage,
  rememberLanguage,
  guestLanguage
} from './i18n.js';

const brand =
  '<a class="brand" href="#home"><img src="/static/arena/mark.svg" alt="">KnowledgeArena</a>';
function mast(page) {
  const u = state.user;
  const links = [
    ['home', 'Home'],
    ['study', 'Study'],
    ['arena', 'Arena'],
    ['library', 'Library'],
    ['leaderboard', 'Leaderboard']
  ];
  if (u?.admin) links.push(['admin', 'Manage']);
  const active = { room: 'arena', practice: 'study', manage: 'admin' }[page] || page;
  const el = document.querySelector('#mast');
  const picker =
    '<select id="language" data-msg-aria="Language"><option lang="zh-CN" value="zh-CN">简体中文</option><option lang="en" value="en">English</option></select>';
  render(
    el,
    '<div class="bar">' +
      brand +
      (u
        ? `<nav class="nav" data-msg-aria="Main navigation">${links.map(([id, label]) => `<a href="#${id}" ${id === active ? 'aria-current="page"' : ''} data-msg>${esc(label)}</a>`).join('')}</nav>${picker}<details class="account"><summary aria-label="${esc(u.name)}"><span class="account-name">${esc(u.name)}</span> <span class="avatar" aria-hidden="true">${esc([...u.name][0]?.toUpperCase())}</span></summary><button id="logout" data-msg>Sign out</button></details>`
        : picker) +
      '</div>'
  );
  const select = el.querySelector('#language');
  select.value = document.documentElement.lang;
  select.onchange = async () => {
    const chosen = select.value;
    select.disabled = true;
    try {
      if (u) await api('language', { language: chosen });
      if (state.user !== u) return;
      if (u) u.language = chosen;
      rememberLanguage(chosen);
      useLanguage(chosen);
    } catch (error) {
      select.value = document.documentElement.lang;
      notify(error.message);
    } finally {
      select.disabled = false;
    }
  };
  action(
    '#logout',
    async () => {
      await api('logout', {});
      state.user = null;
      useLanguage(guestLanguage());
      go('login');
    },
    el
  );
}
function login(root) {
  render(
    root,
    `<div class="login"><section><p class="eyebrow">KnowledgeArena</p><h1 data-msg>Your training room.</h1><img class="hero-art" src="/static/arena/track.svg" alt=""></section><section class="panel"><h2 data-msg>Sign in</h2><form id="login">${field('Username', '<input name="username" autocomplete="username" required>')}${field('Password', '<input type="password" name="password" autocomplete="current-password" required>')}<div class="actions"><button class="accent full" data-msg>Sign in</button></div><p class="muted" data-msg>Use the account provided by your administrator.</p></form></section></div>`
  );
  formAction(
    '#login',
    async (e) => {
      await api('login', Object.fromEntries(new FormData(e.target)));
      state.user = (await api('me')).user;
      useLanguage(state.user?.language ?? guestLanguage());
      go('home');
    },
    root
  );
}
const metric = (label, value) =>
  `<dl class="metric"><dt data-msg>${esc(label)}</dt><dd>${value}</dd></dl>`;
async function home(root) {
  const d = await api('home');
  const total = d.collections.reduce((sum, c) => sum + c.ready, 0);
  const max = Math.max(1, ...d.days.map((x) => x.count));
  render(
    root,
    heading('Training room') +
      `<section class="hero"><div><p class="eyebrow" data-msg>Solo study</p><h2 data-msg>Practice recall.</h2><p>${total ? msg('Ready learning items: {count}. Review a card and speak your answer.', { count: total }) : msg('Your practice starts with a collection of learning items.')}</p><div class="actions"><a class="btn accent" href="#study"><span aria-hidden="true">▷</span> <span data-msg>Start studying</span></a><a class="btn secondary" href="#library" data-msg>Browse library</a></div></div><img class="hero-art" src="/static/arena/track.svg" alt=""></section>
  <div class="metrics">${metric('Due today', d.due)}${metric('Practice this week', d.reviews)}${metric('Spoken accuracy', d.accuracy === null ? '—' : d.accuracy + '%')}${metric('Medals', d.medals)}</div>
  <div class="columns"><section><div class="section-head"><h2 data-msg>Library</h2><a href="#library" data-msg>View all</a></div><div class="list">${
    d.collections
      .slice(0, 5)
      .map(
        (c) =>
          `<a class="list-row" href="#library/${c.id}"><div><strong>${esc(c.name)}</strong><div class="tags">${c.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join('')}</div></div><small>${msg('{count} ready', { count: c.ready })} &nbsp; ›</small></a>`
      )
      .join('') || empty('Your collections will appear here.')
  }</div></section>
  <section><div class="section-head"><h2 data-msg>Arena</h2></div><div class="panel"><p class="eyebrow" data-msg>Multiplayer</p><h3 data-msg>Voice duel</h3><p data-msg>Race another player to finish a correct spoken answer. Each round lasts 30 seconds.</p><div class="actions"><a class="btn" href="#arena">${d.invitations ? msg('View invitations ({count})', { count: d.invitations }) : msg('Enter arena')}</a></div></div></section></div>
  <section><div class="section-head"><h2 data-msg>Practice activity</h2><span class="meta" data-msg>Last 7 days</span></div><div class="panel"><div class="chart" data-msg-aria="Daily practice counts">${d.days.map((day) => `<div><b>${day.count}</b><i style="height:${(day.count / max) * 75}%"></i><span>${dateLabel(day.date, 'weekday')}</span></div>`).join('')}</div><p class="muted">${msg('All time · {spoken} voice answers · Forgot selected {forgot} times', { spoken: d.spoken, forgot: d.forgot })}</p></div></section>`
  );
}
async function board(root) {
  const d = await api('leaderboard');
  render(
    root,
    heading('Leaderboard') +
      `<section class="panel"><h2 data-msg>Medal standings</h2><p class="muted" data-msg>One medal per match win. Players with the same medal count share a rank.</p><table class="ranklist"><thead><tr><th data-msg>Rank</th><th data-msg>Player</th><th data-msg>Medals</th></tr></thead><tbody>${d.players.map((p) => `<tr class="${p.id === state.user.id ? 'mine' : ''}"><td>${p.rank}</td><td>${esc(p.name)}${p.id === state.user.id ? ' ' + msg('(you)') : ''}</td><td>${p.medals}</td></tr>`).join('')}</tbody></table></section>`
  );
}
let controller;
async function route() {
  controller?.abort();
  controller = new AbortController();
  const signal = controller.signal;
  let [page, id, extra] = location.hash.slice(1).split('/');
  if (!state.user) page = 'login';
  else if (!page || page === 'login') page = 'home';
  if (!state.user && location.hash !== '#login') {
    history.replaceState(null, '', '#login');
  }
  mast(page);
  const root = document.createElement('div');
  main.replaceChildren(root);
  render(root, '<p class="muted" role="status" data-msg>Loading…</p>');
  window.scrollTo(0, 0);
  try {
    if (page === 'login') login(root);
    else if (page === 'study')
      await studySetup(
        root,
        id === 'item' && /^\d+$/.test(extra)
          ? { itemId: Number(extra) }
          : /^\d+$/.test(id)
            ? { collectionId: id }
            : {}
      );
    else if (page === 'practice') await practice(root, signal);
    else if (page === 'arena') await arena(root, signal);
    else if (page === 'room' && /^\d+$/.test(id)) await room(root, id, signal);
    else if (page === 'library' || (page === 'manage' && state.user.admin))
      await library(root, page === 'manage', id);
    else if (page === 'admin' && state.user.admin) await admin(root);
    else if (page === 'feedback' && state.user.admin) await feedbackAdmin(root);
    else if (page === 'leaderboard') await board(root);
    else await home(root);
  } catch (e) {
    if (!signal.aborted)
      render(
        root,
        '<section class="panel"><h2 data-msg>Unable to load this page</h2><p>' +
          msg(e.message) +
          '</p><div class="actions"><button id="retry" data-msg>Retry</button></div></section>'
      );
    action('#retry', route, root);
  }
  if (!signal.aborted) updateTitle();
}
document.querySelector('.skip-link').onclick = (e) => {
  e.preventDefault();
  main.focus();
};
try {
  state.user = (await api('me')).user;
  useLanguage(state.user?.language ?? guestLanguage());
} catch (e) {
  notify(e.message);
}
window.addEventListener('hashchange', route);
route();
