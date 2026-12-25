import {
  api,
  esc,
  go,
  heading,
  scopePicker,
  bindScopePicker,
  field,
  action,
  formAction,
  promptHtml,
  back,
  kind,
  dimensionLabel,
  notify
} from './core.js';
import { render, msg, dateLabel, localize, setMessage } from './i18n.js';
import { Recorder } from './recorder.js';
import {
  FEEDBACK_REASONS,
  bindFeedbackPanel,
  feedbackPanel,
  feedbackTrigger,
  submitFeedback
} from './feedback.js';

export async function studySetup(root, preselect = {}) {
  const [lib, current] = await Promise.all([api('home'), api('study/current')]);
  render(
    root,
    heading('Study') +
      `<div class="narrow panel"><h2 data-msg>Choose your practice set</h2><p class="muted" data-msg>Due reviews come first, filled randomly from new items and shuffled.</p><form id="setup">${scopePicker(lib.collections)}${lib.collections.length ? field('Questions', '<input type="number" min="1" max="100" name="count" value="20" required>') : ''}<div class="actions"><button class="accent" data-msg>Start studying</button>${current.prompt ? '<a class="btn secondary" href="#practice" data-msg>Resume session</a>' : ''}</div></form></div>`
  );
  const form = root.querySelector('#setup');
  const startBtn = form.querySelector('button.accent');
  const picker = bindScopePicker(form);
  let preselecting = Boolean(preselect?.itemId);
  formAction(
    '#setup',
    async (e) => {
      if (preselecting) return;
      const sc = await picker.payload();
      await api('study/start', {
        ...sc,
        count: Number(e.target.elements.count?.value ?? 20)
      });
      go('practice');
    },
    root
  );
  if (preselect?.itemId) {
    if (startBtn) startBtn.disabled = true;
    try {
      await picker.preselectItem(preselect.itemId);
    } finally {
      preselecting = false;
      if (startBtn && root.isConnected) startBtn.disabled = false;
    }
  } else if (preselect?.collectionId) {
    const boxes = root.querySelectorAll('[name=collections]');
    boxes.forEach((el) => (el.checked = el.value === String(preselect.collectionId)));
    boxes[0]?.dispatchEvent(new Event('change', { bubbles: true }));
  }
}
export async function practice(root, signal) {
  let card = await api('study/current'),
    recorder,
    started,
    timer,
    retryAudio,
    lastAudio,
    fbOpen = false,
    fbSelected = new Set(),
    fbSubmitting = false,
    sending = false;
  if (signal.aborted) return;
  function release() {
    clearTimeout(timer);
    recorder?.release();
    recorder = null;
  }
  function setRecordingUI(active) {
    const speakBtn = root.querySelector('#speak');
    const cancelBtn = root.querySelector('#cancel-recording');
    const forgotBtn = root.querySelector('#forgot');
    const skipBtn = root.querySelector('#skip');
    const status = root.querySelector('#record-state');
    if (!speakBtn || !cancelBtn || !forgotBtn || !skipBtn || !status) return;
    setMessage(speakBtn, active ? 'Stop & submit' : 'Speak');
    speakBtn.className = active ? 'recording' : 'accent';
    cancelBtn.hidden = !active;
    cancelBtn.disabled = !active;
    forgotBtn.hidden = active;
    forgotBtn.disabled = active;
    skipBtn.hidden = active;
    skipBtn.disabled = active;
    setMessage(status, active ? 'Recording your answer…' : '');
    const feedbackBtn = root.querySelector('.ghost-feedback');
    if (feedbackBtn) {
      feedbackBtn.disabled = active;
      if (active) {
        fbOpen = false;
        root.querySelector('.feedback-panel')?.remove();
        feedbackBtn.setAttribute('aria-expanded', 'false');
      }
    }
  }
  signal.addEventListener('abort', () => {
    release();
    lastAudio = null;
    retryAudio = null;
    fbOpen = false;
    fbSelected.clear();
  }, { once: true });

  function showGrading() {
    return Boolean(card.back && card.can_grade_feedback);
  }
  function hasLocalAudio() {
    return Boolean(
      lastAudio &&
        lastAudio.id === card.id &&
        lastAudio.position === card.position &&
        lastAudio.reviewId === card.review_id
    );
  }
  function syncFeedback() {
    const cardBox = root.querySelector('.study-card');
    if (!cardBox) return;
    // The selection holds only fresh reasons: drop anything the current
    // snapshot already marked as sent (e.g. saved while its reply was lost),
    // so the count, the Submit rule and the payload all use the same set.
    for (const code of card.reported_reasons ?? []) fbSelected.delete(code);
    cardBox.querySelector('.feedback-panel')?.remove();
    const feedbackBtn = cardBox.querySelector('.ghost-feedback');
    if (!feedbackBtn) return;
    feedbackBtn.classList.toggle('reported', (card.reported_reasons?.length ?? 0) > 0);
    feedbackBtn.setAttribute('aria-expanded', String(fbOpen));
    const eyebrow = cardBox.querySelector('.eyebrow');
    if (!fbOpen || !eyebrow) return;
    // The panel sits below the header row so the trigger keeps its corner.
    eyebrow.insertAdjacentHTML(
      'afterend',
      feedbackPanel({
        showGrading: showGrading(),
        hasAudio: hasLocalAudio(),
        submitted: new Set(card.reported_reasons ?? []),
        selected: fbSelected,
        submitting: fbSubmitting,
        format: card.format || 'cloze'
      })
    );
    localize(cardBox.querySelector('.feedback-panel'));
    bindFeedbackPanel(cardBox.querySelector('.feedback-panel'), {
      selected: fbSelected,
      isPending: () => fbSubmitting,
      onSubmit: submitDrawer,
      onCancel: () => {
        fbOpen = false;
        fbSelected.clear();
        syncFeedback();
      }
    });
  }
  // Feedback only ever adds reasons for a target, so a response built before
  // newer acknowledgements must union with what this view already knows.
  function mergeReported(incoming, known) {
    const order = FEEDBACK_REASONS.map((r) => r.code);
    return [...new Set([...(incoming ?? []), ...(known ?? [])])].sort(
      (a, b) => order.indexOf(a) - order.indexOf(b)
    );
  }
  async function submitDrawer() {
    if (fbSubmitting || !fbSelected.size) return;
    const target = { id: card.id, position: card.position };
    const current = () =>
      card.id === target.id &&
      card.position === target.position &&
      !signal.aborted &&
      root.isConnected;
    const reasons = [...fbSelected];
    const gradingSelected = reasons.some(
      (code) => FEEDBACK_REASONS.find((r) => r.code === code)?.group === 'grading'
    );
    fbSubmitting = true;
    const submitBtn = root.querySelector('[data-feedback-submit]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const result = await submitFeedback({
        scene: 'study',
        cardId: card.card_id,
        reviewId: card.review_id,
        reasons,
        audio: showGrading() && gradingSelected && hasLocalAudio() ? lastAudio.audio : null
      });
      // A response for a card/route we already left is inert: the advance
      // reset owns the pending flag, and the current card keeps its own.
      if (!current()) return;
      fbSubmitting = false;
      card.reported_reasons = mergeReported(result.reported_reasons, card.reported_reasons);
      fbOpen = false;
      fbSelected.clear();
      syncFeedback();
      const triggerLabel = root.querySelector('.ghost-feedback [data-msg]');
      if (triggerLabel) {
        setMessage(triggerLabel, '⚑ Reported ({n})', { n: card.reported_reasons.length });
      }
      notify('Feedback submitted');
    } catch (error) {
      if (!current()) return;
      fbSubmitting = false;
      syncFeedback();
      notify(error.message);
    }
  }
  function draw() {
    if (!root.isConnected) return;
    if (card.done) {
      render(
        root,
        heading('Session complete') +
          `<section class="panel narrow"><h2>${msg(card.total ? 'Practice complete' : 'You’re caught up')}</h2><p>${card.total ? msg('Reached the end of this set. Skipped {count}.', { count: card.skips }) : msg('No new or currently due cards in this selection.')}</p><div class="actions"><a class="btn accent" href="#study" data-msg>Choose collections</a><a class="btn secondary" href="#home" data-msg>Training room</a></div></section>`
      );
      return;
    }
    const dimTag =
      card.dimension && !(card.type === 'knowledge' && card.dimension === 'core')
        ? ' · ' + dimensionLabel(card.dimension)
        : '';
    render(
      root,
      heading('Solo practice', '<a href="#study" class="btn outline" data-msg>Leave session</a>') +
        `<div class="narrow"><div class="row-between"><strong>${esc(card.collection)}</strong><span class="meta">${msg('Card {n} / {total}', { n: card.position + 1, total: card.total })}</span></div><div class="progress-track"><i style="width:${((card.position + 1) / card.total) * 100}%"></i></div><article class="study-card"><div class="eyebrow row-between"><span>${kind(card.type, card.genre)}${dimTag}${card.title ? ' · ' + esc(card.title) : ''}</span>${feedbackTrigger(card.reported_reasons?.length ?? 0)}</div><p class="question">${promptHtml(card)}</p>${card.back ? `<div class="badge">${card.back.grade} · ${msg(card.back.label)}</div>${back(card.back, card.back.units)}<p class="muted">${msg('Next review')} · ${dateLabel(card.back.due, 'datetime')}</p><div class="actions"><button id="next" class="accent" data-msg>Next card</button></div>` : `<div class="actions"><button id="speak" class="accent" data-msg>Speak</button><button id="cancel-recording" class="outline" data-msg hidden>Cancel recording</button><button id="forgot" class="secondary" data-msg>Forgot</button><button id="skip" class="outline" data-msg>Skip</button></div><p class="muted" id="record-state" aria-live="polite"></p>`}</article></div>`
    );
    for (const name of ['next', 'skip', 'forgot']) action('#' + name, () => send(name), root);
    action(
      '#speak',
      async () => {
        if (sending) return;
        if (retryAudio) {
          await send('speak', retryAudio);
          return;
        }
        if (recorder?.recording) {
          await finish();
          return;
        }
        const speakBtn = root.querySelector('#speak');
        const attempt = new Recorder();
        recorder = attempt;
        try {
          await attempt.start();
        } catch (error) {
          if (recorder === attempt) {
            release();
            throw error;
          }
          return;
        }
        if (
          recorder !== attempt ||
          sending ||
          signal.aborted ||
          !root.isConnected ||
          !speakBtn?.isConnected
        ) {
          if (recorder === attempt) release();
          return;
        }
        setRecordingUI(true);
        timer = setTimeout(() => finish().catch((e) => notify(e.message)), 119000);
      },
      root,
      () => !sending
    );
    action(
      '#cancel-recording',
      () => {
        if (!recorder?.recording || sending) return;
        release();
        setRecordingUI(false);
      },
      root,
      () => Boolean(recorder?.recording) && !sending
    );
    root.querySelector('.ghost-feedback')?.addEventListener('click', () => {
      if (sending || recorder?.recording) return;
      fbOpen = !fbOpen;
      if (!fbOpen) fbSelected.clear();
      syncFeedback();
    });
    syncFeedback();
  }
  async function finish() {
    if (!recorder?.recording || sending) return;
    clearTimeout(timer);
    root.querySelectorAll('.study-card button').forEach((b) => (b.disabled = true));
    const target = { id: card.id, position: card.position };
    const elapsed = Math.round(performance.now() - started);
    try {
      const audio = await recorder.stop();
      release();
      if (sending || card.id !== target.id || card.position !== target.position || signal.aborted || !root.isConnected)
        return;
      setRecordingUI(false);
      retryAudio = { audio, elapsed, ...target };
      await send('speak', retryAudio);
    } catch (error) {
      if (!retryAudio && !sending && card.id === target.id && card.position === target.position) {
        release();
        setRecordingUI(false);
      }
      throw error;
    }
  }
  async function send(name, voice) {
    if (sending) return;
    sending = true;
    if (!voice) release();
    const payload = {
      id: voice ? voice.id : card.id,
      position: voice ? voice.position : card.position,
      action: name
    };
    const buttons = root.querySelectorAll('.study-card button');
    buttons.forEach((b) => (b.disabled = true));
    let body = payload;
    if (voice) {
      body = new FormData();
      for (const [k, v] of Object.entries(payload)) body.set(k, v);
      body.set('elapsed', voice.elapsed);
      body.set('audio', voice.audio, 'answer.wav');
      setMessage(root.querySelector('#record-state'), 'Grading your answer…');
    }
    try {
      const previous = card.position;
      const previousCard = card;
      card = await api('study/act', body);
      retryAudio = null;
      release();
      sending = false;
      // The view is gone: finish cleanup without writing any state back.
      if (signal.aborted || !root.isConnected) return;
      // Retain the WAV only when this upload actually produced the returned review.
      if (name === 'speak' && voice && card.audio_accepted && card.review_id) {
        lastAudio = {
          id: voice.id,
          position: voice.position,
          reviewId: card.review_id,
          audio: voice.audio
        };
      }
      if (card.position !== previous) {
        lastAudio = null;
        fbOpen = false;
        fbSelected.clear();
        fbSubmitting = false;
      } else if (previousCard.reported_reasons?.length) {
        // Same card: the act response was built before a concurrent feedback
        // POST landed, and the server only ever adds reasons — keep what this
        // view already acknowledged (read at response time, submitDrawer may
        // have confirmed reasons while the act was in flight).
        card.reported_reasons = mergeReported(card.reported_reasons, previousCard.reported_reasons);
      }
      draw();
      if (card.position !== previous) started = performance.now();
    } catch (e) {
      sending = false;
      buttons.forEach((b) => {
        if (!b.dataset.busy && !b.closest('.feedback-panel')) b.disabled = false;
      });
      syncFeedback();
      if (voice) {
        setMessage(
          root.querySelector('#record-state'),
          'Grading failed. Retry your recording or skip this card.'
        );
        setMessage(root.querySelector('#speak'), 'Retry grading');
      }
      throw e;
    }
  }
  draw();
  started = performance.now();
}
