import { api } from './core.js';
import { msg, setMessage } from './i18n.js';

export const FEEDBACK_REASONS = [
  {
    code: 'trivial_point',
    group: 'question',
    label: 'Key point not important',
    formats: ['cloze', 'open_qa']
  },
  { code: 'too_many_blanks', group: 'question', label: 'Too many blanks', formats: ['cloze'] },
  {
    code: 'blank_too_long',
    group: 'question',
    label: 'Too much content in one blank',
    formats: ['cloze']
  },
  {
    code: 'unclear_question',
    group: 'question',
    label: 'Question wording is unclear',
    formats: ['open_qa']
  },
  {
    code: 'answer_too_long',
    group: 'question',
    label: 'Reference answer is too long to speak',
    formats: ['open_qa']
  },
  { code: 'correct_marked_wrong', group: 'grading', label: 'Correct but marked wrong' },
  {
    code: 'partial_should_be_correct',
    group: 'grading',
    label: 'Half right should count as correct'
  }
];

// Stateless render helpers: the host view owns {open, selected, submitted,
// submitting} state so re-renders (e.g. duel polling) never lose drawer state.
export function feedbackTrigger(count = 0, disabled = false) {
  const label = count ? msg('⚑ Reported ({n})', { n: count }) : msg('⚑ Feedback');
  return (
    '<button type="button" class="ghost-feedback' +
    (count ? ' reported' : '') +
    '" aria-haspopup="true" aria-expanded="false"' +
    (disabled ? ' disabled' : '') +
    '>' +
    label +
    '</button>'
  );
}

export function feedbackPanel({
  showGrading,
  hasAudio,
  submitted,
  selected,
  submitting = false,
  format = 'cloze'
}) {
  const groups = ['question', ...(showGrading ? ['grading'] : [])];
  const chips = groups
    .map((group) => {
      const groupLabel = group === 'question' ? msg('Question issues') : msg('Grading issues');
      return (
        '<div class="feedback-group"><div class="feedback-group-label">' +
        groupLabel +
        '</div><div class="chips" role="group">' +
        FEEDBACK_REASONS.filter(
          (reason) =>
            reason.group === group && (!reason.formats || reason.formats.includes(format))
        )
          .map((reason) => {
            const sent = submitted.has(reason.code);
            const on = selected.has(reason.code);
            return (
              '<button type="button" class="chip' +
              (sent ? ' sent' : '') +
              '" data-code="' +
              reason.code +
              '" aria-pressed="' +
              (on ? 'true' : 'false') +
              '"' +
              (sent ? ' disabled' : '') +
              '>' +
              msg(reason.label) +
              (sent ? msg('✓ Sent') : '') +
              '</button>'
            );
          })
          .join('') +
        '</div></div>'
      );
    })
    .join('');
  const note = showGrading
    ? '<p class="audio-note' +
      (hasAudio ? '' : ' warn') +
      '">' +
      msg(
        hasAudio
          ? 'Your voice recording for this answer will be attached to help debug grading.'
          : 'Local recording unavailable (e.g. after page reload). Text & grading snapshot will still be saved.'
      ) +
      '</p>'
    : '';
  const count = selected.size;
  return (
    '<div class="feedback-panel">' +
    chips +
    note +
    '<div class="feedback-actions"><button type="button" class="outline" data-feedback-cancel data-msg>Cancel</button>' +
    '<button type="button" class="accent" data-feedback-submit' +
    (count && !submitting ? '' : ' disabled') +
    '>' +
    msg('Submit feedback ({n})', { n: count }) +
    '</button></div></div>'
  );
}

// Wire the current panel to host callbacks. The binder owns the DOM details:
// chip pressed state, the localized count label and the submit-enabled rule
// are all derived here from the host-owned `selected` Set. `isPending` is read
// live on every chip change so a request started after binding keeps Submit
// locked.
export function bindFeedbackPanel(panel, { selected, isPending = () => false, onSubmit, onCancel }) {
  const submitBtn = panel.querySelector('[data-feedback-submit]');
  const refresh = () => {
    setMessage(submitBtn, 'Submit feedback ({n})', { n: selected.size });
    submitBtn.disabled = !selected.size || isPending();
  };
  panel.addEventListener('click', (event) => {
    const chip = event.target.closest('.chip:not(.sent)');
    if (chip) {
      if (selected.has(chip.dataset.code)) selected.delete(chip.dataset.code);
      else selected.add(chip.dataset.code);
      chip.setAttribute('aria-pressed', String(selected.has(chip.dataset.code)));
      refresh();
      return;
    }
    if (event.target.closest('[data-feedback-cancel]')) {
      onCancel();
      return;
    }
    if (event.target.closest('[data-feedback-submit]')) {
      // Live lock: check the host's pending state at request start, disable
      // immediately, and re-derive the lock when the attempt settles so a
      // failure re-enables Submit without waiting for a re-render.
      if (isPending() || !selected.size) return;
      submitBtn.disabled = true;
      Promise.resolve(onSubmit()).finally(() => refresh());
      return;
    }
  });
}

export function submitFeedback({ scene, cardId, reviewId, duelId, roundId, reasons, audio }) {
  const duel = scene === 'duel';
  if (audio) {
    const body = new FormData();
    body.set('scene', scene);
    if (duel) {
      body.set('duel_id', duelId);
      body.set('round_id', roundId);
    } else {
      body.set('card_id', cardId);
      if (reviewId) body.set('review_id', reviewId);
    }
    body.set('reasons', reasons.join(','));
    body.set('audio', audio, 'answer.wav');
    return api('feedback', body);
  }
  const body = duel
    ? { scene, duel_id: duelId, round_id: roundId, reasons }
    : { scene, card_id: cardId, reasons };
  if (!duel && reviewId) body.review_id = reviewId;
  return api('feedback', body);
}
