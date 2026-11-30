import { api, state, main, esc, go, heading, empty, field, formAction, action, notify } from './core.js';
import { studySetup, practice } from './study.js';
import { arena, room } from './arena.js';
import { library, admin } from './admin.js';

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
  el.innerHTML =
    '<div class="bar">' +
    brand +
    (u
      ? `<nav class="nav" aria-label="Main navigation">${links.map(([id, label]) => `<a href="#${id}" ${id === active ? 'aria-current="page"' : ''}>${label}</a>`).join('')}</nav><details class="account"><summary>${esc(u.name)} <span class="avatar" aria-hidden="true">${esc([...u.name][0]?.toUpperCase())}</span></summary><button id="logout">Sign out</button></details>`
      : '') +
    '</div>';
  action(
    '#logout',
    async () => {
      await api('logout', {});
      state.user = null;
      go('login');
    },
    el
  );
}
function login(root) {
  root.innerHTML = `<div class="login"><section><p class="eyebrow">KnowledgeArena</p><h1>Your training<br>room.</h1><img class="hero-art" src="/static/arena/track.svg" alt=""></section><section class="panel"><h2>Sign in</h2><form id="login">${field('Username', '<input name="username" autocomplete="username" required>')}${field('Password', '<input type="password" name="password" autocomplete="current-password" required>')}<div class="actions"><button class="accent full">Sign in</button></div><p class="muted">Use the account provided by your administrator.</p></form></section></div>`;
  formAction(
    '#login',
    async (e) => {
      await api('login', Object.fromEntries(new FormData(e.target)));
      state.user = (await api('me')).user;
      go('home');
    },
    root
  );
}
const metric = (label, value) => `<dl class="metric"><dt>${label}</dt><dd>${value}</dd></dl>`;
async function home(root) {
  const d = await api('home');
  const total = d.collections.reduce((sum, c) => sum + c.ready, 0);
  const max = Math.max(1, ...d.days.map((x) => x.count));
  root.innerHTML =
    heading('Training room') +
    `<section class="hero"><div><p class="eyebrow">Solo study</p><h2>Practice recall.</h2><p>${total ? `${total} ready learning item${total === 1 ? '' : 's'} across your collections. Review a card and speak your answer.` : 'Your practice starts with a collection of learning items.'}</p><div class="actions"><a class="btn accent" href="#study"><span aria-hidden="true">▷</span> Start studying</a><a class="btn secondary" href="#library">Browse library</a></div></div><img class="hero-art" src="/static/arena/track.svg" alt=""></section>
  <div class="metrics">${metric('Due today', d.due)}${metric('Practice this week', d.reviews)}${metric('Spoken accuracy', d.accuracy === null ? '—' : d.accuracy + '%')}${metric('Medals', d.medals)}</div>
  <div class="columns"><section><div class="section-head"><h2>Library</h2><a href="#library">View all</a></div><div class="list">${
    d.collections
      .slice(0, 5)
      .map(
        (c) =>
          `<a class="list-row" href="#library/${c.id}"><div><strong>${esc(c.name)}</strong><div class="tags">${c.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join('')}</div></div><small>${c.ready} ready &nbsp; ›</small></a>`
      )
      .join('') || empty('Your collections will appear here.')
  }</div></section>
  <section><div class="section-head"><h2>Arena</h2></div><div class="panel"><p class="eyebrow">Multiplayer</p><h3>Voice duel</h3><p>Race another player to finish a correct spoken answer. Each round lasts 30 seconds.</p><div class="actions"><a class="btn" href="#arena">${d.invitations ? 'View invitations (' + d.invitations + ')' : 'Enter arena'}</a></div></div></section></div>
  <section><div class="section-head"><h2>Practice activity</h2><span class="meta">Last 7 days</span></div><div class="panel"><div class="chart" aria-label="Daily practice counts">${d.days.map((day) => `<div><b>${day.count}</b><i style="height:${(day.count / max) * 75}%"></i><span>${new Date(day.date + 'T12:00:00').toLocaleDateString('en', { weekday: 'short' })}</span></div>`).join('')}</div><p class="muted">All time · ${d.spoken} voice answers · Forgot selected ${d.forgot} times</p></div></section>`;
}
async function board(root) {
  const d = await api('leaderboard');
  root.innerHTML =
    heading('Leaderboard') +
    `<section class="panel"><h2>Medal standings</h2><p class="muted">One medal per match win. Players with the same medal count share a rank.</p><table class="ranklist"><thead><tr><th>Rank</th><th>Player</th><th>Medals</th></tr></thead><tbody>${d.players.map((p) => `<tr class="${p.id === state.user.id ? 'mine' : ''}"><td>${p.rank}</td><td>${esc(p.name)}${p.id === state.user.id ? ' (you)' : ''}</td><td>${p.medals}</td></tr>`).join('')}</tbody></table></section>`;
}
let controller;
async function route() {
  controller?.abort();
  controller = new AbortController();
  const signal = controller.signal;
  let [page, id] = location.hash.slice(1).split('/');
  if (!state.user) page = 'login';
  else if (!page || page === 'login') page = 'home';
  if (!state.user && location.hash !== '#login') {
    history.replaceState(null, '', '#login');
  }
  mast(page);
  const root = document.createElement('div');
  main.replaceChildren(root);
  root.innerHTML = '<p class="muted" role="status">Loading…</p>';
  window.scrollTo(0, 0);
  try {
    if (page === 'login') login(root);
    else if (page === 'study') await studySetup(root, id);
    else if (page === 'practice') await practice(root, signal);
    else if (page === 'arena') await arena(root, signal);
    else if (page === 'room' && /^\d+$/.test(id)) await room(root, id, signal);
    else if (page === 'library' || (page === 'manage' && state.user.admin))
      await library(root, page === 'manage', id);
    else if (page === 'admin' && state.user.admin) await admin(root);
    else if (page === 'leaderboard') await board(root);
    else await home(root);
  } catch (e) {
    if (!signal.aborted)
      root.innerHTML =
        '<section class="panel"><h2>Unable to load this page</h2><p>' +
        esc(e.message) +
        '</p><div class="actions"><button id="retry">Retry</button></div></section>';
    action('#retry', route, root);
  }
  if (!signal.aborted)
    document.title = (root.querySelector('h1')?.textContent || 'Home') + ' · KnowledgeArena';
}
document.querySelector('.skip-link').onclick = (e) => {
  e.preventDefault();
  main.focus();
};
try {
  state.user = (await api('me')).user;
} catch (e) {
  notify(e.message);
}
window.addEventListener('hashchange', route);
route();
