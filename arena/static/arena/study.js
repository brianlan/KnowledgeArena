import {
  api,
  esc,
  go,
  heading,
  scopePicker,
  selected,
  action,
  formAction,
  blank,
  back,
  kind,
  notify
} from './core.js';
import { Recorder } from './recorder.js';

export async function studySetup(root, preselect) {
  const [lib, current] = await Promise.all([api('home'), api('study/current')]);
  root.innerHTML =
    heading('Study') +
    `<div class="narrow panel"><h2>Choose your practice set</h2><p class="muted">Due reviews come first, followed by new items.</p><form id="setup">${scopePicker(lib.collections)}<div class="actions"><button class="accent">Start studying</button>${current.prompt ? '<a class="btn secondary" href="#practice">Resume session</a>' : ''}</div></form></div>`;
  if (preselect) {
    const boxes = root.querySelectorAll('[name=collections]');
    boxes.forEach((el) => (el.checked = el.value === preselect));
    boxes[0]?.dispatchEvent(new Event('change', { bubbles: true }));
  }
  formAction(
    '#setup',
    async (e) => {
      await api('study/start', { collections: selected(e.target) });
      go('practice');
    },
    root
  );
}
export async function practice(root, signal) {
  let card = await api('study/current'),
    recorder,
    started,
    timer,
    retryAudio;
  if (signal.aborted) return;
  function release() {
    clearTimeout(timer);
    recorder?.release();
    recorder = null;
  }
  signal.addEventListener('abort', release, { once: true });
  function draw() {
    if (!root.isConnected) return;
    if (card.done) {
      root.innerHTML =
        heading('Session complete') +
        `<section class="panel narrow"><h2>${card.total ? 'Practice complete' : 'You’re caught up'}</h2><p>${card.total ? `Reached the end of this set. Skipped ${card.skips}.` : 'No new or currently due cards in this selection.'}</p><div class="actions"><a class="btn accent" href="#study">Choose collections</a><a class="btn secondary" href="#home">Training room</a></div></section>`;
      return;
    }
    root.innerHTML =
      heading('Solo practice', '<a href="#study" class="btn outline">Leave session</a>') +
      `<div class="narrow"><div class="row-between"><strong>${esc(card.collection)}</strong><span class="meta">Card ${card.position + 1} / ${card.total}</span></div><div class="progress-track"><i style="width:${((card.position + 1) / card.total) * 100}%"></i></div><article class="study-card"><div class="eyebrow">${kind(card.type)}${card.title ? ' · ' + esc(card.title) : ''}</div><p class="question">${blank(card.prompt)}</p>${card.back ? `<div class="badge">${card.back.grade} · ${esc(card.back.label)}</div>${back(card.back, card.back.units)}<p class="muted">Next review: ${new Date(card.back.due).toLocaleString('en')}</p><div class="actions"><button id="next" class="accent">Next card</button></div>` : `<div class="actions"><button id="speak" class="accent">Speak</button><button id="forgot" class="secondary">Forgot</button><button id="skip" class="outline">Skip</button></div><p class="muted" id="record-state" aria-live="polite"></p>`}</article></div>`;
    for (const name of ['next', 'skip', 'forgot']) action('#' + name, () => send(name), root);
    action(
      '#speak',
      async () => {
        if (retryAudio) {
          await send('speak', retryAudio);
          return;
        }
        if (recorder?.recording) {
          await finish();
          return;
        }
        recorder = new Recorder();
        try {
          await recorder.start();
        } catch (error) {
          release();
          throw error;
        }
        if (!root.isConnected) {
          release();
          return;
        }
        const btn = root.querySelector('#speak');
        btn.textContent = 'Stop & submit';
        btn.className = 'recording';
        root.querySelector('#record-state').textContent = 'Recording your answer…';
        root.querySelector('#skip').disabled = root.querySelector('#forgot').disabled = true;
        timer = setTimeout(() => finish().catch((e) => notify(e.message)), 119000);
      },
      root
    );
  }
  async function finish() {
    clearTimeout(timer);
    const elapsed = Math.round(performance.now() - started);
    const audio = await recorder.stop();
    release();
    retryAudio = { audio, elapsed };
    await send('speak', retryAudio);
  }
  async function send(name, voice) {
    const payload = { id: card.id, position: card.position, action: name };
    const buttons = root.querySelectorAll('.study-card button');
    buttons.forEach((b) => (b.disabled = true));
    let body = payload;
    if (voice) {
      body = new FormData();
      for (const [k, v] of Object.entries(payload)) body.set(k, v);
      body.set('elapsed', voice.elapsed);
      body.set('audio', voice.audio, 'answer.wav');
      root.querySelector('#record-state').textContent = 'Grading your answer…';
    }
    try {
      const previous = card.position;
      card = await api('study/act', body);
      retryAudio = null;
      release();
      draw();
      if (card.position !== previous) started = performance.now();
    } catch (e) {
      buttons.forEach((b) => (b.disabled = false));
      if (voice) {
        root.querySelector('#record-state').textContent =
          'Grading failed. Retry your recording or skip this card.';
        root.querySelector('#speak').textContent = 'Retry grading';
      }
      throw e;
    }
  }
  draw();
  started = performance.now();
}
