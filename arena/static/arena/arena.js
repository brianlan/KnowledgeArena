import {
  api,
  esc,
  go,
  state,
  heading,
  scopePicker,
  bindScopePicker,
  selected,
  formAction,
  action,
  field,
  empty,
  promptHtml,
  back,
  dimensionLabel,
  notify
} from './core.js';
import { render, msg, setMessage } from './i18n.js';
import { Recorder } from './recorder.js';
import {
  FEEDBACK_REASONS,
  feedbackTrigger,
  feedbackPanel,
  bindFeedbackPanel,
  submitFeedback
} from './feedback.js';

const GRADING = new Set(
  FEEDBACK_REASONS.filter((r) => r.group === 'grading').map((r) => r.code)
);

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
    <div id="mode-fields"></div><button class="accent" id="join-button" data-msg>Find a match</button></form></section><aside class="stack"><section class="panel"><p class="eyebrow" data-msg>Head to head</p><h2 data-msg>How to score</h2><p data-msg>Answer the same fill-in or open-ended question in 30 seconds. The earliest adjusted stop time wins the point: knowledge and classical answers allow a 3s partial penalty, while passages require a complete answer.</p><p class="muted" data-msg>Win the match to earn one medal. A tie awards none.</p></section><section><div class="section-head"><h2 data-msg>Recent matches</h2></div><div class="list" id="history"></div></section></aside></div>`
  );
  const form = root.querySelector('#join');
  const picker = bindScopePicker(form);
  function modeFields() {
    const invite = form.elements.mode.value === 'invite';
    form.querySelectorAll('details.scope-items').forEach((el) => {
      el.hidden = !invite;
    });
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
      const mode = form.elements.mode.value;
      const invite = mode === 'invite';
      const scopeData = invite ? await picker.payload() : { collections: selected(form) };
      const body = invite
        ? {
            mode,
            player: form.elements.player.value,
            size: form.elements.size.value,
            ...scopeData
          }
        : {
            mode,
            minimum: form.elements.minimum.value,
            maximum: form.elements.maximum.value,
            ...scopeData
          };
      const result = await api('arena/enter', body);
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
    heldNumber = null,
    syncs = 0;
  // In-memory per-round recordings: grading feedback for a round attaches the
  // round's WAV while the match room stays open. Cleared on leaving the room.
  const roundAudios = new Map();
  // Host-owned drawer state: 700ms polling re-renders never drop the open
  // drawer or the checked chips (reveal uses one slot, finished one per round).
  const fbState = { open: false, selected: new Set(), submitting: false, roundNumber: null };
  const finishedFeedback = new Map();
  // Each pause/resume click owns one action object, tracked from the click
  // until its own reply settles. The round number identifies the data, not
  // the click: completions compare object identity, so a late reply can
  // never act on a newer action's state. An opening's drawer may only open
  // after ITS OWN pause POST was answered (`accepted`), so a poll for an
  // older pause can never expose Cancel. Both locks end with their reveal:
  // advance or leaving reveal retires them, while the latest retired click
  // may still report why the server refused it. Cancel's resume keeps the
  // trigger unavailable until it settles, so the resume write cannot be
  // overtaken by a new opening.
  let opening = null; // { number, accepted } | null
  let resuming = null; // { number } of the outstanding resume, if any
  // The identity of the latest feedback click, kept for notices: the locks
  // end with their reveal, but the player's latest intent may still need to
  // report why the server refused it. A newer reveal pause or finished
  // feedback click replaces it; an advance that merely retires the locks
  // does not.
  let latestIntent = null;
  let fbAttempts = 0;
  // Reasons this view has already confirmed per round (round_id → set): a
  // room response built before an acknowledgement must never erase it.
  const acknowledged = new Map();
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
  function roundOutcome(r) {
    if (r.outcome === 'void') return msg('Round void · grading unavailable');
    if (!r.point) return msg('No point this round');
    return r.point === state.user.id
      ? msg('You won this point')
      : msg('{name} won this point', { name: r.point === d.a.id ? d.a.name : d.b.name });
  }
  function resultText() {
    return roundOutcome(d);
  }
  // Feedback only ever adds reasons for a round, so a response built before
  // newer acknowledgements must union with what this view already confirmed
  // (the same rule the study flow applies per card).
  function mergeReported(incoming, known) {
    const order = FEEDBACK_REASONS.map((r) => r.code);
    return [...new Set([...(incoming ?? []), ...(known ?? [])])].sort(
      (a, b) => order.indexOf(a) - order.indexOf(b)
    );
  }
  function apply(snapshot) {
    d = snapshot;
    for (const r of d.rounds || []) {
      const known = acknowledged.get(r.round_id);
      if (known) r.reported_reasons = mergeReported(r.reported_reasons, known);
    }
    const mine = acknowledged.get(d.round_id);
    if (mine) d.reported_reasons = mergeReported(d.reported_reasons, mine);
    offset = Date.parse(d.time) - Date.now();
    if (opening !== null) {
      const wanted = opening.number;
      if (
        opening.accepted &&
        !fbState.open &&
        d.state === 'reveal' &&
        d.number === wanted &&
        d.pause?.me_paused
      ) {
        opening = null;
        openDrawer(wanted);
      } else if (d.state !== 'reveal' || d.number !== wanted) {
        // Advance or leaving reveal retires the click. An unpaused read of
        // the same reveal does not: a request that started later may still
        // have read before the pause commit.
        opening = null;
      }
    }
    if (
      resuming !== null &&
      (d.state !== 'reveal' || d.number !== resuming.number)
    ) {
      // Cancel's lock ends with its reveal: after an advance the next
      // reveal can pause before the old resume reply arrives, and that old
      // completion may no longer clear a replacement's lock.
      resuming = null;
    }
    draw();
  }
  // One guarded apply point: a response may only redraw the room when no
  // newer request was started, so a delayed reply (e.g. a resume landing
  // after the match finished) can never replace the current room state.
  async function act(payload) {
    const seq = ++syncs;
    const response = await request('/act', payload);
    if (seq !== syncs || signal.aborted) return null;
    apply(response);
    return response;
  }
  function openDrawer(number) {
    // At most one live opening: a late pause reply must never re-initialize
    // an already-open drawer (that would wipe the user's selection).
    if (fbState.open) return;
    fbState.open = true;
    fbState.attempt = ++fbAttempts;
    fbState.roundNumber = number;
    fbState.selected = new Set();
    fbState.submitting = false;
    draw();
  }
  async function openRevealFeedback() {
    if (fbState.open || opening !== null || resuming !== null) return;
    const pausedNumber = d.number;
    // Claim the opening before the request: the trigger renders unavailable
    // across redraws, so one opening can never send two pause POSTs.
    const mine = { number: pausedNumber, accepted: false };
    opening = mine;
    const intent = {};
    latestIntent = intent;
    draw();
    try {
      const fresh = await act({ action: 'feedback_pause', number: pausedNumber });
      if (!fresh) {
        // This click's pause was answered by the server, but a newer request
        // started and the reply was discarded as stale. Only now may a
        // matching paused reveal open the drawer — one already displayed or
        // the next confirming snapshot — so a poll for an older pause can
        // never expose Cancel before the click's own acceptance. An older
        // unpaused read must not consume the accepted click; advance or
        // leaving reveal still retires it.
        if (signal.aborted || opening !== mine) return;
        mine.accepted = true;
        if (d.state === 'reveal' && d.number === pausedNumber && d.pause?.me_paused) {
          opening = null;
          openDrawer(pausedNumber);
        }
        return;
      }
    } catch (error) {
      // Locks end with their reveal, but the latest feedback click may
      // still report why the server refused it. A newer click that already
      // completed must keep its own outcome: only the latest intent's
      // refusal is delivered, and the superseded catch neither notifies nor
      // refreshes.
      if (signal.aborted || intent !== latestIntent) return;
      opening = null;
      notify(error.message);
      await refresh();
      return;
    }
    if (signal.aborted || opening !== mine) return;
    opening = null;
    openDrawer(pausedNumber);
  }
  async function cancelRevealFeedback() {
    if (resuming !== null) return;
    const roundNumber = fbState.roundNumber;
    fbState.open = false;
    fbState.selected = new Set();
    // An explicit close also retires an in-flight or awaiting opening, so a
    // late pause reply can never reinstate the pause or reopen the drawer.
    opening = null;
    // The resume write must not be overtaken by a new opening: the trigger
    // stays unavailable until this reply settles, but only within this
    // reveal — advance or leaving reveal retires the lock with its round.
    const mine = { number: roundNumber };
    resuming = mine;
    draw();
    try {
      await act({ action: 'feedback_resume', number: roundNumber });
    } catch (error) {
      // A retired or superseded resume no longer owns any controls; only
      // its own still-attached failure may notify.
      if (signal.aborted || resuming !== mine) return;
      notify(error.message);
      await refresh();
    } finally {
      if (!signal.aborted && resuming === mine) {
        resuming = null;
        draw();
      }
    }
  }
  async function submitDuelFeedback(roundId, number, selected, st) {
    const attempt = st.attempt;
    const reasons = [...selected];
    st.submitting = true;
    try {
      const result = await submitFeedback({
        scene: 'duel',
        duelId: d.id,
        roundId,
        reasons,
        audio: reasons.some((r) => GRADING.has(r)) ? roundAudios.get(number) : null
      });
      const sent = new Set(result.reported_reasons || []);
      // Reasons only accumulate per round: an older reply accepted after a
      // newer one must union into the cache, never replace it.
      acknowledged.set(roundId, mergeReported(sent, acknowledged.get(roundId)));
      const round = (d.rounds || []).find((r) => r.round_id === roundId);
      if (round) {
        round.reported_reasons = mergeReported(
          result.reported_reasons,
          round.reported_reasons
        );
      } else if (d.round_id === roundId) {
        d.reported_reasons = mergeReported(
          result.reported_reasons,
          d.reported_reasons
        );
      }
      // The acknowledgement carries every changed value. A superseded reply
      // only redraws the recorded reasons (badge, Sent chips); the owning
      // attempt reconciles its selection, closes the drawer and renders once.
      if (signal.aborted || attempt !== st.attempt) {
        draw();
        return;
      }
      st.submitting = false;
      // Reconcile the selection with what the server actually recorded.
      for (const code of [...selected]) if (sent.has(code)) selected.delete(code);
      st.open = false;
      notify('Feedback submitted');
      draw();
      if (d.state !== 'finished') await refresh();
    } catch (error) {
      if (signal.aborted || attempt !== st.attempt) return;
      st.submitting = false;
      notify(error.message);
      draw();
    }
  }
  function partialNote(status, other, point) {
    const mine = status === 'partial';
    const opp = other === 'partial';
    if (!mine && !opp) return '';
    let note;
    if (!point) {
      note = mine
        ? 'Your answer was graded partial (+3s penalty).'
        : "Opponent's answer was graded partial (+3s penalty).";
    } else if (point === state.user.id) {
      note =
        mine && opp
          ? 'Both answers were graded partial (+3s penalty), and you won the round.'
          : mine
            ? 'Your answer was graded partial (+3s penalty) and still won the round.'
            : "Opponent's answer was graded partial (+3s penalty); your complete answer took the point.";
    } else {
      note =
        mine && opp
          ? 'Both answers were graded partial (+3s penalty); opponent won the round.'
          : mine
            ? 'Your answer was graded partial (+3s penalty); opponent won the point.'
            : 'Opponent answered partially (+3s penalty) and still won the round.';
    }
    return `<p class="muted" data-msg>${esc(note)}</p>`;
  }
  function revealNote() {
    return partialNote(d.status, d.opponent_status, d.point);
  }
  function generationHint() {
    const required = d.required ?? Math.min(2, d.size);
    if (d.size === 1) return msg('Both players can get ready once the question is generated.');
    if (d.size === 2) return msg('Both players can get ready once both questions are generated.');
    return msg('Ready after {count} questions; the rest generate during play.', { count: required });
  }
  async function refresh() {
    if (reading || signal.aborted) return;
    reading = true;
    const seq = ++syncs;
    try {
      const fresh = await request('');
      if (signal.aborted || seq !== syncs) return;
      apply(fresh);
    } finally {
      reading = false;
    }
  }
  function draw() {
    if (fbState.open && fbState.roundNumber !== d.number) {
      // The round moved on while the drawer was open (e.g. the 60s cap
      // expired); close it so the current state renders cleanly.
      fbState.open = false;
      fbState.selected = new Set();
    }
    // Pause status is deliberately excluded: tick() updates the timer bar in
    // place from the polled payload, so polling never re-renders the card
    // while the drawer is open.
    const key = JSON.stringify([
      d.state,
      d.number,
      d.prompt,
      d.format,
      d.dimension,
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
      d.pending,
      d.waiting_for_question,
      pending,
      recorder.recording,
      starting,
      fbState.open,
      fbState.submitting,
      opening,
      resuming,
      (d.reported_reasons || []).length,
      (d.rounds || [])
        .map((r) => {
          const st = finishedFeedback.get(r.number);
          return `${st?.open ? 1 : 0}${st?.submitting ? 1 : 0}`;
        })
        .join(',') + '|' +
        (d.rounds || []).map((r) => (r.reported_reasons || []).length).join(',')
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
    const scopeLabel = d.item_titles?.length
      ? esc(d.item_titles.join(' · '))
      : esc(d.collections.join(' · '));
    const dimTag = d.dimension && d.dimension !== 'core' ? ' · ' + dimensionLabel(d.dimension) : '';
    let body;
    if (d.state === 'invited')
      body = `<h2>${msg(d.b.id === state.user.id ? 'Duel invitation' : 'Invitation sent')}</h2><p>${scopeLabel} · ${msg('Questions: {count}', { count: d.size })}</p><div class="actions">${d.b.id === state.user.id ? btn('accept', 'Accept invitation') : ''}${btn('cancel', d.a.id === state.user.id ? 'Cancel invitation' : 'Decline', 'outline')}</div>`;
    else if (d.state === 'generating') {
      const percent = Math.round((d.generated / d.size) * 100);
      body = `<div class="stack"><h2 data-msg>Preparing the match</h2><div class="row-between" role="status"><p id="generation-status">${msg('{count} of {total} fresh questions ready.', { count: d.generated, total: d.size })}</p><strong>${percent}%</strong></div><div class="progress-track" role="progressbar" aria-labelledby="generation-status" aria-valuemin="0" aria-valuemax="${d.size}" aria-valuenow="${d.generated}"><i style="width:${percent}%"></i></div><p class="muted">${generationHint()}</p></div>`;
    } else if (d.state === 'ready')
      body = `<h2 data-msg>Ready check</h2>${d.item_titles?.length ? `<p class="muted">${scopeLabel}</p>` : ''}<p>${esc(d.a.name)} · ${msg(d.ready_a ? 'Ready' : 'Waiting')}<br>${esc(d.b.name)} · ${msg(d.ready_b ? 'Ready' : 'Waiting')}</p><div class="actions">${myReady ? msg('Waiting for your opponent…') : btn('ready', 'Enable mic & ready up')}</div>${d.pending ? `<p class="muted">${msg('{count} of {total} fresh questions ready.', { count: d.generated, total: d.size })}</p>` : ''}`;
    else if (d.state === 'playing' && !d.prompt)
      body = '<h2 data-msg>Get ready</h2><p class="timer" id="clock"></p>';
    else if (d.state === 'playing')
      body = `<div class="row-between"><span class="eyebrow">${msg('Round {n} / {total}', { n: d.number, total: d.size })}${dimTag}</span><span class="timer" id="clock"></span></div>${d.collection ? `<p>${esc(d.collection)}</p>` : ''}<p class="question">${promptHtml({ format: d.format, prompt: d.prompt })}</p>${pending || d.submission ? `<p class="badge" role="status">${msg(pending || ['grading', 'upload'].includes(d.submission) ? 'Checking your answer…' : 'Answer received · waiting for the result')}</p>` : `<div class="actions">${recorder.recording ? btn('finish', 'Stop & submit', 'recording') + btn('cancel-recording', 'Cancel recording', 'outline') : btn('speak', 'Speak', 'accent', starting || !roundOpen())}</div><p class="muted" data-msg>Stop recording before time runs out to submit.</p>`}`;
    else if (d.state === 'reveal') {
      const reasons = d.reported_reasons || [];
      // Mirror the study flow: a reason recorded by any reply (even a
      // superseded one) can no longer be part of the live selection.
      for (const code of reasons) fbState.selected.delete(code);
      const trigger = fbState.open
        ? ''
        : feedbackTrigger(reasons.length, opening !== null || resuming !== null);
      const panel = fbState.open
        ? feedbackPanel({
            showGrading: Boolean(d.gradable),
            hasAudio: roundAudios.has(d.number),
            submitted: new Set(reasons),
            selected: fbState.selected,
            submitting: fbState.submitting,
            format: d.format || d.back?.format || 'cloze'
          })
        : '';
      body =
        `<div class="row-between"><span class="eyebrow">${msg('Round {n} / {total}', { n: d.number, total: d.size })}${dimTag}</span>${trigger}</div><h2>${resultText()}</h2>${revealNote()}${back(d.back, d.units)}${panel}` +
        '<div class="timer-bar" role="status"><span class="timer-status" id="timer-status"></span><span class="timer-note" id="timer-note"></span><span id="clock"></span></div>';
    }
    else if (d.state === 'finished') {
      const rounds = (d.rounds || []).map((r) => {
        let st = finishedFeedback.get(r.number);
        if (!st) {
          st = {
            open: false,
            expanded: false,
            selected: new Set(),
            submitting: false,
            roundNumber: r.number
          };
          finishedFeedback.set(r.number, st);
        }
        const reasons = r.reported_reasons || [];
        // Mirror the study flow: prune newly recorded reasons from the live
        // selection so a Sent chip is never counted or submitted again.
        for (const code of reasons) st.selected.delete(code);
        const rDim = r.dimension && r.dimension !== 'core' ? `<span class="tag">${dimensionLabel(r.dimension)}</span>` : '';
        const tags =
          rDim +
          `<span class="tag">${roundOutcome(r)}</span>` +
          `<span class="tag" data-msg>${roundAudios.has(r.number) ? 'Recording retained' : 'No voice recording'}</span>` +
          (reasons.length ? `<span class="tag reported">⚑ ${reasons.length}</span>` : '');
        const trigger = st.open
          ? ''
          : `<span class="round-feedback" data-round-feedback="${r.number}">${feedbackTrigger(reasons.length)}</span>`;
        const panel = st.open
          ? feedbackPanel({
              showGrading: Boolean(r.gradable),
              hasAudio: roundAudios.has(r.number),
              submitted: new Set(reasons),
              selected: st.selected,
              submitting: st.submitting,
              format: r.format || r.back?.format || 'cloze'
            })
          : '';
        return (
          `<details class="round-item"${st.open || st.expanded ? ' open' : ''} data-number="${r.number}">` +
          `<summary><span class="round-label">${msg('Round {n}', { n: r.number })}</span>${tags}</summary>` +
          (r.back
            ? `${partialNote(r.status, r.opponent_status, r.point)}<p class="question">${promptHtml(r.back)}</p>${back(r.back, r.units)}`
            : '<p class="muted" data-msg>Round void · grading unavailable</p>') +
          trigger +
          panel +
          '</details>'
        );
      });
      const shortened =
        d.played < d.requested
          ? `<p class="muted">${msg('Planned {requested} questions; {failed} failed to generate, so the match settled on the {played} played.', { requested: d.requested, failed: d.failed, played: d.played })}</p>`
          : '';
      body = `<p class="eyebrow" data-msg>Final score</p><h2>${d.winner === null ? msg('Match tied') : d.winner === state.user.id ? msg('You won a medal!') : msg('{name} wins', { name: d.winner === d.a.id ? d.a.name : d.b.name })}</h2>${shortened}<div class="actions"><a class="btn accent" href="#arena" data-msg>Back to arena</a><a class="btn secondary" href="#leaderboard" data-msg>Leaderboard</a></div><div class="round-list">${rounds.join('')}</div>`;
    }
    else {
      const threshold =
        d.message === 'Question generation failed. Start a new match to try again.'
          ? `<p class="muted">${msg('A match needs {count} generated questions before it can start.', { count: d.required })}</p>`
          : '';
      body = `<h2 data-msg>Match closed</h2><p>${msg(d.message)}</p>${threshold}<div class="actions"><a class="btn secondary" href="#arena" data-msg>Back to arena</a></div>`;
    }
    render(
      root,
      heading('Match room', '<a class="btn outline" href="#arena" data-msg>Arena lobby</a>') +
        `<div class="narrow">${score}<article class="study-card">${body}</article></div>`
    );
    if (d.state === 'reveal') {
      if (root.querySelector('.ghost-feedback'))
        action('.ghost-feedback', openRevealFeedback, root);
      const panel = root.querySelector('.feedback-panel');
      if (panel)
        bindFeedbackPanel(panel, {
          selected: fbState.selected,
          isPending: () => fbState.submitting,
          onSubmit: () => submitDuelFeedback(d.round_id, d.number, fbState.selected, fbState),
          onCancel: cancelRevealFeedback
        });
    } else if (d.state === 'finished') {
      root.querySelectorAll('.round-item').forEach((el) => {
        const number = Number(el.dataset.number);
        const round = (d.rounds || []).find((x) => x.number === number);
        const st = finishedFeedback.get(number);
        // Native expansion survives the post-submit re-render.
        el.addEventListener('toggle', () => {
          st.expanded = el.open;
        });
        if (el.querySelector('[data-round-feedback]'))
          action(
            '[data-round-feedback]',
            () => {
              // Starting the finished feedback flow replaces the latest
              // feedback intent, so a retired reveal click's late refusal
              // can never overwrite this flow's outcome.
              latestIntent = {};
              st.open = true;
              st.attempt = ++fbAttempts;
              st.selected = new Set();
              st.submitting = false;
              draw();
            },
            el
          );
        const panel = el.querySelector('.feedback-panel');
        if (panel)
          bindFeedbackPanel(panel, {
            selected: st.selected,
            isPending: () => st.submitting,
            onSubmit: () => submitDuelFeedback(round.round_id, round.number, st.selected, st),
            onCancel: () => {
              st.open = false;
              st.selected = new Set();
              draw();
            }
          });
      });
    }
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
          // Retain the verified recording so this round's grading feedback
          // can attach it (reveal drawer or finished accordion). A completion
          // racing a page leave must not refill the cleared map.
          if (!signal.aborted) roundAudios.set(number, audio);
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
    if (d.state === 'reveal') {
      // The timer bar updates in place on every tick so 700ms polling and
      // pause changes never re-render the card (drawer state stays intact).
      const bar = root.querySelector('.timer-bar');
      if (bar) {
        const p = d.pause || {};
        const status = root.querySelector('#timer-status');
        const note = root.querySelector('#timer-note');
        if (p.me_paused || p.opponent_paused) {
          bar.classList.add('paused');
          bar.classList.remove('resuming', 'waiting');
          if (status) status.classList.remove('badge');
          setMessage(status, '⏸ Paused');
          setMessage(
            note,
            p.me_paused && p.opponent_paused
              ? 'Both are submitting feedback'
              : p.me_paused
                ? 'You are submitting feedback'
                : 'Opponent is submitting feedback'
          );
          const left = p.cap_at ? remainingMs(p.cap_at) : 0;
          if (el) setMessage(el, 'Feedback pause ends in {n}s', { n: Math.ceil(left / 1000) });
        } else if (p.resuming) {
          bar.classList.remove('paused', 'waiting');
          if (status) status.classList.remove('badge');
          bar.classList.add('resuming');
          setMessage(status, '');
          setMessage(note, '');
          if (el) setMessage(el, 'Resuming in {n}s', { n: Math.ceil(remaining / 1000) });
        } else if (d.waiting_for_question) {
          bar.classList.remove('paused', 'resuming');
          bar.classList.add('waiting');
          if (status) status.classList.add('badge');
          setMessage(status, 'Generating the next question…');
          setMessage(
            note,
            'Continues automatically when the question is ready; the answer window is still 30 seconds.'
          );
          if (el) setMessage(el, '');
        } else {
          bar.classList.remove('paused', 'waiting', 'resuming');
          if (status) status.classList.remove('badge');
          setMessage(status, '');
          setMessage(note, '');
          if (el)
            setMessage(el, d.last_round ? 'Settling in {n}s' : 'Continuing in {n}s', {
              n: Math.ceil(remaining / 1000)
            });
        }
      }
    } else if (el) setMessage(el, '{n}s', { n: Math.ceil(remaining / 1000) });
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
      roundAudios.clear();
      release();
    },
    { once: true }
  );
}
