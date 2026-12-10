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
import { render, msg, setMessage } from './i18n.js';
import { Recorder } from './recorder.js';

function roomLink(d) {
  const other = d.a.id === state.user.id ? d.b : d.a;
  const status =
    d.state === 'invited'
      ? d.b.id === state.user.id
        ? 'Incoming invitation'
        : 'Invitation sent'
      : d.state;
  return `<a class="list-row" href="#room/${d.id}"><span><strong>${esc(other.name)}</strong><br><small>${msg(status)} · ${msg('Questions: {count}', { count: d.size })}</small></span><span class="arrow" aria-hidden="true">›</span></a>`;
}
export async function arena(root, signal) {
  const [home, first] = await Promise.all([api('home'), api('arena')]);
  if (signal.aborted) return;
  const available = home.collections.reduce((s, c) => s + c.ready, 0);
  const count = Math.min(5, Math.max(1, available));
  render(
    root,
    heading('Duel arena') +
      `<div id="active-rooms"></div><div class="columns"><section class="panel"><h2 data-msg>Set up a duel</h2><form id="join">${scopePicker(home.collections)}
    ${field('Play mode', '<select name="mode"><option value="match" data-msg>Random matchmaking</option><option value="invite" data-msg>Invite a player</option></select>')}
    <div id="mode-fields"></div><button class="accent" id="join-button" data-msg>Find a match</button></form></section><aside class="stack"><section class="panel"><p class="eyebrow" data-msg>Head to head</p><h2 data-msg>How to score</h2><p data-msg>Answer the same fill-in question in 30 seconds. The earliest adjusted stop time wins the point: partial knowledge answers add a 3s penalty, while passages require a complete answer.</p><p class="muted" data-msg>Win the match to earn one medal. A tie awards none.</p></section><section><div class="section-head"><h2 data-msg>Recent matches</h2></div><div class="list" id="history"></div></section></aside></div>`
  );
  const form = root.querySelector('#join');
  function modeFields() {
    const invite = form.elements.mode.value === 'invite';
    render(
      root.querySelector('#mode-fields'),
      invite
        ? field(
            'Opponent',
            '<select name="player" required><option value="" data-msg>Choose a player</option>' +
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
            '</div>'
    );
    setMessage(root.querySelector('#join-button'), invite ? 'Send invitation' : 'Find a match');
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
    render(
      root.querySelector('#active-rooms'),
      (data.ticket
        ? `<div class="panel row-between"><div><h3 data-msg>Finding an opponent…</h3><p class="muted">${msg('{min}–{max} questions · Keep this room open.', { min: data.ticket.minimum, max: data.ticket.maximum })}</p></div><button id="leave" class="outline" data-msg>Leave queue</button></div>`
        : '') +
        (data.rooms.length
          ? `<div class="section-head"><h2 data-msg>Invitations &amp; active matches</h2></div><div class="list">${data.rooms.map(roomLink).join('')}</div><br>`
          : '')
    );
    render(
      root.querySelector('#history'),
      data.history.map(roomLink).join('') || empty('No completed matches yet.')
    );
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
    starting = false,
    signature = '',
    offset = 0,
    heldNumber = null;
  let poll, clock;
  const release = () => {
    recorder.release();
    recorder = new Recorder();
    heldNumber = null;
    starting = false;
  };
  const remainingMs = (end) => Math.max(0, Date.parse(end) - Date.now() - offset);
  const roundOpen = () =>
    d?.state === 'playing' && Boolean(d.prompt) && remainingMs(d.deadline) > 0;
  const request = (name, body) => api('arena/' + id + name, body);
  function resultText() {
    if (d.outcome === 'void') return msg('Round void · grading unavailable');
    if (!d.point) return msg('No point this round');
    return d.point === state.user.id
      ? msg('You won this point')
      : msg('{name} won this point', { name: d.point === d.a.id ? d.a.name : d.b.name });
  }
  function revealNote() {
    const mine = d.status === 'partial';
    const other = d.opponent_status === 'partial';
    if (!mine && !other) return '';
    let note;
    if (!d.point) {
      note =
        mine && other
          ? 'Both answers were graded partial (+3s penalty).'
          : mine
            ? 'Your answer was graded partial (+3s penalty).'
            : "Opponent's answer was graded partial (+3s penalty).";
    } else if (d.point === state.user.id) {
      note =
        mine && other
          ? 'Both answers were graded partial (+3s penalty), and you won the round.'
          : mine
            ? 'Your answer was graded partial (+3s penalty) and still won the round.'
            : "Opponent's answer was graded partial (+3s penalty); your complete answer took the point.";
    } else {
      note =
        mine && other
          ? 'Both answers were graded partial (+3s penalty); opponent won the round.'
          : mine
            ? 'Your answer was graded partial (+3s penalty); opponent won the point.'
            : 'Opponent answered partially (+3s penalty) and still won the round.';
    }
    return `<p class="muted" data-msg>${esc(note)}</p>`;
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
      d.collection,
      d.submission,
      d.status,
      d.opponent_status,
      d.winner_status,
      d.point,
      d.ready_a,
      d.ready_b,
      d.outcome,
      d.generated,
      pending,
      recorder.recording,
      starting
    ]);
    if (signature === key) return;
    signature = key;
    if (d.state === 'finished' || d.state === 'cancelled') {
      clearInterval(poll);
      clearInterval(clock);
      release();
    } else if (heldNumber !== null && (d.state !== 'playing' || heldNumber !== d.number)) release();
    const score = `<div class="score"><div><small>${esc(d.a.name)}</small><b>${d.score_a}</b></div><span data-msg>vs</span><div><small>${esc(d.b.name)}</small><b>${d.score_b}</b></div></div>`;
    const btn = (id, label, cls = 'accent', disabled = false) =>
      `<button id="${id}" class="${cls}" data-msg${disabled ? ' disabled' : ''}>${esc(label)}</button>`;
    const myReady = d.a.id === state.user.id ? d.ready_a : d.ready_b;
    let body;
    if (d.state === 'invited')
      body = `<h2>${msg(d.b.id === state.user.id ? 'Duel invitation' : 'Invitation sent')}</h2><p>${esc(d.collections.join(' · '))} · ${msg('Questions: {count}', { count: d.size })}</p><div class="actions">${d.b.id === state.user.id ? btn('accept', 'Accept invitation') : ''}${btn('cancel', d.a.id === state.user.id ? 'Cancel invitation' : 'Decline', 'outline')}</div>`;
    else if (d.state === 'generating') {
      const percent = Math.round((d.generated / d.size) * 100);
      body = `<div class="stack"><h2 data-msg>Preparing the match</h2><div class="row-between" role="status"><p id="generation-status">${msg('{count} of {total} fresh questions ready.', { count: d.generated, total: d.size })}</p><strong>${percent}%</strong></div><div class="progress-track" role="progressbar" aria-labelledby="generation-status" aria-valuemin="0" aria-valuemax="${d.size}" aria-valuenow="${d.generated}"><i style="width:${percent}%"></i></div><p class="muted" data-msg>Both players can get ready when all questions are complete.</p></div>`;
    } else if (d.state === 'ready')
      body = `<h2 data-msg>Ready check</h2><p>${esc(d.a.name)} · ${msg(d.ready_a ? 'Ready' : 'Waiting')}<br>${esc(d.b.name)} · ${msg(d.ready_b ? 'Ready' : 'Waiting')}</p><div class="actions">${myReady ? msg('Waiting for your opponent…') : btn('ready', 'Enable mic & ready up')}</div>`;
    else if (d.state === 'playing' && !d.prompt)
      body = '<h2 data-msg>Get ready</h2><p class="timer" id="clock"></p>';
    else if (d.state === 'playing')
      body = `<div class="row-between"><span class="eyebrow">${msg('Round {n} / {total}', { n: d.number, total: d.size })}</span><span class="timer" id="clock"></span></div>${d.collection ? `<p>${esc(d.collection)}</p>` : ''}<p class="question">${blank(d.prompt)}</p>${pending || d.submission ? `<p class="badge" role="status">${msg(pending || ['grading', 'upload'].includes(d.submission) ? 'Checking your answer…' : 'Answer received · waiting for the result')}</p>` : `<div class="actions">${recorder.recording ? btn('finish', 'Stop & submit', 'recording') + btn('cancel-recording', 'Cancel recording', 'outline') : btn('speak', 'Speak', 'accent', starting || !roundOpen())}</div><p class="muted" data-msg>Stop recording before time runs out to submit.</p>`}`;
    else if (d.state === 'reveal')
      body = `<span class="eyebrow">${msg('Round {n} / {total}', { n: d.number, total: d.size })}</span><h2>${resultText()}</h2>${revealNote()}${back(d.back, d.units)}<p class="muted">${msg('Continuing in')} <span id="clock"></span></p>`;
    else if (d.state === 'finished')
      body = `<p class="eyebrow" data-msg>Final score</p><h2>${d.winner === null ? msg('Match tied') : d.winner === state.user.id ? msg('You won a medal!') : msg('{name} wins', { name: d.winner === d.a.id ? d.a.name : d.b.name })}</h2><div class="actions"><a class="btn accent" href="#arena" data-msg>Back to arena</a><a class="btn secondary" href="#leaderboard" data-msg>Leaderboard</a></div>${d.back ? `<details><summary data-msg>Last round</summary>${revealNote()}${back(d.back, d.units)}</details>` : ''}`;
    else
      body = `<h2 data-msg>Match closed</h2><p>${msg(d.message)}</p><div class="actions"><a class="btn secondary" href="#arena" data-msg>Back to arena</a></div>`;
    render(
      root,
      heading('Match room', '<a class="btn outline" href="#arena" data-msg>Arena lobby</a>') +
        `<div class="narrow">${score}<article class="study-card">${body}</article></div>`
    );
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
        if (starting || !roundOpen()) {
          root.querySelectorAll('#speak,#finish,#cancel-recording').forEach((b) => (b.disabled = true));
          return;
        }
        const number = d.number;
        const attempt = recorder;
        starting = true;
        heldNumber = number;
        try {
          await attempt.start();
        } catch (error) {
          if (attempt === recorder) {
            release();
            if (!signal.aborted) draw();
            throw error;
          }
          return;
        }
        if (attempt !== recorder) return;
        starting = false;
        if (signal.aborted || d.number !== number || !roundOpen()) {
          release();
          if (!signal.aborted) draw();
          return;
        }
        draw();
      },
      root,
      () => roundOpen() && !pending && !d?.submission && !starting
    );
    action(
      '#cancel-recording',
      () => {
        if (!recorder.recording || pending) return;
        recorder.cancel();
        draw();
      },
      root
    );
    action(
      '#finish',
      async () => {
        const number = d.number;
        const attempt = recorder;
        pending = true;
        try {
          const frozen = attempt.stop();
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
          if (attempt === recorder) release();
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
    const remaining = remainingMs(end);
    if (el) setMessage(el, '{n}s', { n: Math.ceil(remaining / 1000) });
    if (d.state === 'playing' && d.prompt && remaining === 0) {
      root.querySelectorAll('#speak,#finish,#cancel-recording').forEach((b) => (b.disabled = true));
      if (recorder.recording || heldNumber !== null) release();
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
