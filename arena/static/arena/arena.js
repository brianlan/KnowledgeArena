import {
  api,
  esc,
  go,
  state,
  heading,
  scopePicker,
  selected,
  formAction,
  action,
  field,
  empty,
  blank,
  back,
  notify
} from './core.js';
import { Recorder } from './recorder.js';

function roomLink(d) {
  const other = d.a.id === state.user.id ? d.b : d.a;
  const status =
    d.state === 'invited'
      ? d.b.id === state.user.id
        ? 'Incoming invitation'
        : 'Invitation sent'
      : d.state;
  return `<a class="list-row" href="#room/${d.id}"><span><strong>${esc(other.name)}</strong><br><small>${esc(status)} · ${d.size} question${d.size === 1 ? '' : 's'}</small></span><span class="arrow" aria-hidden="true">›</span></a>`;
}
export async function arena(root, signal) {
  const [home, first] = await Promise.all([api('home'), api('arena')]);
  if (signal.aborted) return;
  const available = home.collections.reduce((s, c) => s + c.ready, 0);
  const count = Math.min(5, Math.max(1, available));
  root.innerHTML =
    heading('Duel arena') +
    `<div id="active-rooms"></div><div class="columns"><section class="panel"><h2>Set up a duel</h2><form id="join">${scopePicker(home.collections)}
    ${field('Play mode', '<select name="mode"><option value="match">Random matchmaking</option><option value="invite">Invite a player</option></select>')}
    <div id="mode-fields"></div><button class="accent" id="join-button">Find a match</button></form></section><aside class="stack"><section class="panel"><p class="eyebrow">Head to head</p><h2>How to score</h2><p>Answer the same fill-in question in 30 seconds. The first player to finish recording a fully correct answer takes the point.</p><p class="muted">Win the match to earn one medal. A tie awards none.</p></section><section><div class="section-head"><h2>Recent matches</h2></div><div class="list" id="history"></div></section></aside></div>`;
  const form = root.querySelector('#join');
  function modeFields() {
    const invite = form.elements.mode.value === 'invite';
    root.querySelector('#mode-fields').innerHTML = invite
      ? field(
          'Opponent',
          '<select name="player" required><option value="">Choose a player</option>' +
            first.players.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join('') +
            '</select>'
        ) +
        field(
          'Questions',
          `<input type="number" min="1" max="100" name="size" value="${count}" required>`
        )
      : '<div class="field-row">' +
        field(
          'Minimum questions',
          '<input type="number" min="1" max="100" name="minimum" value="1" required>'
        ) +
        field(
          'Maximum questions',
          `<input type="number" min="1" max="100" name="maximum" value="${count}" required>`
        ) +
        '</div>';
    root.querySelector('#join-button').textContent = invite ? 'Send invitation' : 'Find a match';
  }
  modeFields();
  form.elements.mode.onchange = modeFields;
  let queued = false,
    reading = false;
  function draw(data) {
    if (signal.aborted) return;
    if (queued && !data.ticket) {
      const match = data.rooms.find((d) => d.state !== 'invited');
      if (match) {
        go('room/' + match.id);
        return;
      }
    }
    queued = !!data.ticket;
    root.querySelector('#active-rooms').innerHTML =
      (data.ticket
        ? `<div class="panel row-between"><div><h3>Finding an opponent…</h3><p class="muted">${data.ticket.minimum}–${data.ticket.maximum} questions · Keep this room open.</p></div><button id="leave" class="outline">Leave queue</button></div>`
        : '') +
      (data.rooms.length
        ? `<div class="section-head"><h2>Invitations &amp; active matches</h2></div><div class="list">${data.rooms.map(roomLink).join('')}</div><br>`
        : '');
    root.querySelector('#history').innerHTML =
      data.history.map(roomLink).join('') || empty('No completed matches yet.');
    form.querySelector('#join-button').disabled =
      queued || data.rooms.some((d) => d.state !== 'invited');
    action(
      '#leave',
      async () => {
        await api('arena/enter', { mode: 'leave' });
        await refresh();
      },
      root
    );
  }
  async function refresh() {
    if (reading) return;
    reading = true;
    try {
      draw(await api('arena'));
    } finally {
      reading = false;
    }
  }
  draw(first);
  formAction(
    '#join',
    async () => {
      const result = await api('arena/enter', {
        ...Object.fromEntries(new FormData(form)),
        collections: selected(form)
      });
      if (result.room) go('room/' + result.room);
      else await refresh();
    },
    root
  );
  const poll = setInterval(() => refresh().catch((e) => notify(e.message)), 2500);
  signal.addEventListener('abort', () => clearInterval(poll), { once: true });
}
export async function room(root, id, signal) {
  let d,
    recorder = new Recorder(),
    reading = false,
    pending = false,
    signature = '',
    offset = 0,
    heldNumber = null;
  let poll, clock;
  const release = () => {
    recorder.release();
    recorder = new Recorder();
    heldNumber = null;
  };
  const request = (name, body) => api('arena/' + id + name, body);
  function resultText() {
    if (d.outcome === 'void') return 'Round void · grading unavailable';
    if (!d.point) return 'No point this round';
    return d.point === state.user.id
      ? 'You won this point'
      : (d.point === d.a.id ? d.a.name : d.b.name) + ' won this point';
  }
  async function refresh() {
    if (reading || signal.aborted) return;
    reading = true;
    try {
      const fresh = await request('');
      if (signal.aborted) return;
      d = fresh;
      offset = Date.parse(d.time) - Date.now();
      draw();
    } finally {
      reading = false;
    }
  }
  function draw() {
    const key = JSON.stringify([
      d.state,
      d.number,
      d.prompt,
      d.submission,
      d.ready_a,
      d.ready_b,
      d.outcome,
      d.generated,
      pending,
      recorder.recording
    ]);
    if (signature === key) return;
    signature = key;
    if (d.state === 'finished' || d.state === 'cancelled') {
      clearInterval(poll);
      clearInterval(clock);
      release();
    } else if (heldNumber !== null && (d.state !== 'playing' || heldNumber !== d.number)) release();
    const score = `<div class="score"><div><small>${esc(d.a.name)}</small><b>${d.score_a}</b></div><span>vs</span><div><small>${esc(d.b.name)}</small><b>${d.score_b}</b></div></div>`;
    const btn = (id, label, cls = 'accent') => `<button id="${id}" class="${cls}">${label}</button>`;
    const myReady = d.a.id === state.user.id ? d.ready_a : d.ready_b;
    let body;
    if (d.state === 'invited')
      body = `<h2>${d.b.id === state.user.id ? 'Duel invitation' : 'Invitation sent'}</h2><p>${esc(d.collections.join(' · '))} · ${d.size} questions</p><div class="actions">${d.b.id === state.user.id ? btn('accept', 'Accept invitation') : ''}${btn('cancel', d.a.id === state.user.id ? 'Cancel invitation' : 'Decline', 'outline')}</div>`;
    else if (d.state === 'generating')
      body = `<h2>Preparing the match</h2><p>${d.generated} of ${d.size} fresh questions ready.</p>`;
    else if (d.state === 'ready')
      body = `<h2>Ready check</h2><p>${esc(d.a.name)} · ${d.ready_a ? 'Ready' : 'Waiting'}<br>${esc(d.b.name)} · ${d.ready_b ? 'Ready' : 'Waiting'}</p><div class="actions">${myReady ? 'Waiting for your opponent…' : btn('ready', 'Enable mic &amp; ready up')}</div>`;
    else if (d.state === 'playing' && !d.prompt)
      body = '<h2>Get ready</h2><p class="timer" id="clock"></p>';
    else if (d.state === 'playing')
      body = `<div class="row-between"><span class="eyebrow">Round ${d.number} / ${d.size}</span><span class="timer" id="clock"></span></div>${d.title ? `<p>${esc(d.title)}</p>` : ''}<p class="question">${blank(d.prompt)}</p>${pending || d.submission ? `<p class="badge" role="status">${pending || ['grading', 'upload'].includes(d.submission) ? 'Checking your answer…' : 'Answer received · waiting for the result'}</p>` : `<div class="actions">${recorder.recording ? btn('finish', 'Stop &amp; submit', 'recording') : btn('speak', 'Speak')}</div><p class="muted">Stop recording before time runs out to submit.</p>`}`;
    else if (d.state === 'reveal')
      body = `<span class="eyebrow">Round ${d.number} / ${d.size}</span><h2>${esc(resultText())}</h2>${back(d.back, d.units)}<p class="muted">Continuing in <span id="clock"></span></p>`;
    else if (d.state === 'finished')
      body = `<p class="eyebrow">Final score</p><h2>${d.winner === null ? 'Match tied' : d.winner === state.user.id ? 'You won a medal!' : esc(d.winner === d.a.id ? d.a.name : d.b.name) + ' wins'}</h2><div class="actions"><a class="btn accent" href="#arena">Back to arena</a><a class="btn secondary" href="#leaderboard">Leaderboard</a></div>${d.back ? `<details><summary>Last round</summary>${back(d.back, d.units)}</details>` : ''}`;
    else
      body = `<h2>Match closed</h2><p>${esc(d.message)}</p><div class="actions"><a class="btn secondary" href="#arena">Back to arena</a></div>`;
    root.innerHTML =
      heading('Match room', '<a class="btn outline" href="#arena">Arena lobby</a>') +
      `<div class="narrow">${score}<article class="study-card">${body}</article></div>`;
    for (const name of ['ready', 'accept', 'cancel'])
      action(
        '#' + name,
        async () => {
          if (name === 'ready') await recorder.prepare();
          await request('/act', { action: name });
          await refresh();
        },
        root
      );
    action(
      '#speak',
      async () => {
        const number = d.number;
        try {
          await recorder.start();
        } catch (error) {
          release();
          throw error;
        }
        if (signal.aborted || d.number !== number || d.state !== 'playing') {
          release();
          return;
        }
        heldNumber = number;
        draw();
      },
      root
    );
    action(
      '#finish',
      async () => {
        const number = d.number;
        pending = true;
        try {
          const frozen = recorder.stop();
          draw();
          const audio = await frozen;
          const hash = await crypto.subtle.digest('SHA-256', await audio.arrayBuffer());
          const digest = Array.from(new Uint8Array(hash), (byte) =>
            byte.toString(16).padStart(2, '0')
          ).join('');
          const receipt = await request('/act', { action: 'stop', number, digest });
          const data = new FormData();
          data.set('submission', receipt.submission);
          data.set('audio', audio, 'answer.wav');
          await request('/audio', data);
        } finally {
          pending = false;
          release();
          await refresh();
          if (!signal.aborted) draw();
        }
      },
      root
    );
    tick();
  }
  function tick() {
    if (!d) return;
    const el = root.querySelector('#clock');
    const end = d.state === 'playing' && d.prompt ? d.deadline : d.clock;
    const remaining = Math.max(0, Date.parse(end) - Date.now() - offset);
    if (el) el.textContent = Math.ceil(remaining / 1000) + 's';
    if (d.state === 'playing' && d.prompt && remaining === 0) {
      root.querySelectorAll('#speak,#finish').forEach((b) => (b.disabled = true));
      if (recorder.recording) release();
    }
  }
  await refresh();
  if (signal.aborted || d.state === 'finished' || d.state === 'cancelled') return;
  poll = setInterval(() => refresh().catch((e) => notify(e.message)), 700);
  clock = setInterval(tick, 150);
  signal.addEventListener(
    'abort',
    () => {
      clearInterval(poll);
      clearInterval(clock);
      release();
    },
    { once: true }
  );
}
