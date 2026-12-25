import {
  api,
  esc,
  heading,
  kind,
  dimensionLabel,
  formatLabel,
  field,
  empty,
  formAction,
  action,
  notify,
  back,
  promptHtml
} from './core.js';

import { render, msg, setMessage, dateLabel } from './i18n.js';
import { FEEDBACK_REASONS } from './feedback.js';

const REASON_LABELS = Object.fromEntries(FEEDBACK_REASONS.map((r) => [r.code, r.label]));

const attributionText = (attr) =>
  attr ? [attr.period, attr.author, attr.source].filter(Boolean).join(' · ') : '';

function targetRows(item) {
  const targets = item.targets || [];
  if (!targets.length) return '<p class="muted" data-msg>No targets yet.</p>';
  return (
    '<div class="targets-list">' +
    targets
      .map((t) => {
        const status = t.archived
          ? 'Archived'
          : t.ready
            ? 'Ready'
            : t.job?.state === 'failed'
              ? 'Failed'
              : 'Preparing';
        const jobLine = t.job
          ? `<small>${msg('Generation')} · ${msg(t.job.state)} ${t.job.error ? msg(t.job.error) : ''}</small>`
          : '';
        const preview = t.card
          ? `<details><summary data-msg>Preview active card</summary><p class="source">${promptHtml(t.card)}</p>${back(t.card)}</details>`
          : '';
        const buttons = item.archived
          ? ''
          : t.archived
            ? `<button type="button" class="outline" data-target-id="${t.id}" data-target-action="restore" data-msg>Restore</button>`
            : `<button type="button" class="secondary" data-target-id="${t.id}" data-target-action="refresh" data-msg>Refresh card</button><button type="button" class="outline danger" data-target-id="${t.id}" data-target-action="archive" data-msg>Archive</button>`;
        return (
          `<div class="target-row" data-target-row="${t.id}">` +
          `<div class="row-between"><div class="item-meta"><strong>${dimensionLabel(t.dimension)}</strong><span class="tag">${formatLabel(t.format)}</span><code>${esc(t.key)}</code></div><span class="tag">${msg(status)}</span></div>` +
          jobLine +
          preview +
          (buttons ? `<div class="actions">${buttons}</div>` : '') +
          '</div>'
        );
      })
      .join('') +
    '</div>'
  );
}

function editFormHtml(item, collections) {
  if (item.archived) return '';
  if (item.type === 'classical') {
    return (
      `<details><summary data-msg>Edit item</summary><form class="edit">` +
      field('Collection', '<select name="collection">' + options(collections, item.collection) + '</select>') +
      field('Title', '<input name="title" maxlength="240" value="' + esc(item.title) + '">') +
      '<p class="muted" data-msg>Edit classical source text by re-importing structured YAML/JSON.</p>' +
      '<button data-msg>Save item</button></form></details>'
    );
  }
  const attr = item.attribution || {};
  const attrFields =
    item.type === 'passage'
      ? '<div class="field-row">' +
        field('Author (optional)', `<input name="author" maxlength="120" value="${esc(attr.author || '')}">`) +
        field('Period (optional)', `<input name="period" maxlength="120" value="${esc(attr.period || '')}">`) +
        '</div>' +
        field('Source (optional)', `<input name="source" maxlength="120" value="${esc(attr.source || '')}">`)
      : '';
  return (
    `<details><summary data-msg>Edit item</summary><form class="edit">` +
    field('Collection', '<select name="collection">' + options(collections, item.collection) + '</select>') +
    field('Title', '<input name="title" maxlength="240" value="' + esc(item.title) + '">') +
    attrFields +
    field('Source text', '<textarea rows="4" name="text" required>' + esc(item.text) + '</textarea>') +
    '<p class="muted" data-msg>Edits keep review history. For a different learning goal, archive this item and import a new one.</p>' +
    '<button data-msg>Save and regenerate</button></form></details>'
  );
}

function options(rows, id) {
  return rows
    .map((c) => `<option value="${c.id}" ${c.id === id ? 'selected' : ''}>${esc(c.name)}</option>`)
    .join('');
}
export async function library(root, manage = false, initial = '') {
  let page = 1,
    filter = initial,
    term = '';
  const expandedTargets = new Set();
  async function load() {
    const qs = new URLSearchParams({ page, collection: filter, q: term, manage: manage ? '1' : '0' });
    const data = await api('library?' + qs);
    render(
      root,
      heading(
        manage ? 'Manage library' : 'Library',
        manage
          ? '<a class="btn secondary" href="#admin" data-msg>Admin tools</a><a class="btn secondary" href="#feedback" data-msg>User feedback</a>'
          : filter
            ? '<a class="btn accent" href="#study/' +
              Number(filter) +
              '" data-msg>Study this collection</a>'
            : ''
      ) +
        `<form class="searchbar panel"><label class="field"><span data-msg>Search items</span><input type="search" name="q" value="${esc(term)}"></label>${field('Collection', `<select name="collection"><option value="" data-msg>All collections</option>${options(data.collections, Number(filter))}</select>`)}<button data-msg>Apply filters</button></form><div class="section-head"><h2 data-msg>Learning items</h2><span class="meta">${msg('{count} items', { count: data.total })}</span></div><div class="list">` +
        (data.items
          .map((i) => {
            const attrLine = attributionText(i.attribution);
            const targetBadge = msg('{ready}/{total} ready', {
              ready: i.ready_count ?? (i.ready ? 1 : 0),
              total: i.target_count ?? 1
            });
            return (
              `<article class="entry panel" data-id="${i.id}"><div class="row-between"><span class="eyebrow">${kind(i.type, i.genre)} · ${esc(i.collection_name)}</span><span class="tag">${msg(i.archived ? 'Archived' : i.ready ? 'Ready' : i.job?.state === 'failed' ? 'Failed' : 'Preparing')}</span></div>${i.title ? `<h3>${esc(i.title)}</h3>` : ''}${attrLine || i.source_id ? `<div class="item-meta">${attrLine ? `<small>${esc(attrLine)}</small>` : ''}${manage && i.source_id ? `<code>${esc(i.source_id)}</code>` : ''}</div>` : ''}<p class="source">${esc(i.text)}</p><div class="item-meta"><small>${targetBadge}</small></div>${
                manage
                  ? `<small>${msg('Generation')} · ${msg(i.job?.state || '—')} ${i.job?.error ? msg(i.job.error) : ''}</small>
       <details class="targets-panel"${expandedTargets.has(i.id) ? ' open' : ''}><summary>${msg('Targets ({ready}/{total})', { ready: i.ready_count ?? 0, total: i.target_count ?? 0 })}</summary>${targetRows(i)}</details>
       ${editFormHtml(i, data.collections)}
       <div class="actions">${i.archived ? '<button class="outline" data-job="restore" data-msg>Restore</button>' : '<button class="secondary" data-job="refresh" data-msg>Generate new card</button><button class="outline" data-job="redecompose" data-msg>Re-decompose</button><button class="outline danger" data-job="archive" data-msg>Archive</button>'}</div>`
                  : i.ready
                    ? `<div class="actions"><a class="btn secondary" href="#study/item/${i.id}" data-msg>Study this item</a></div>`
                    : ''
              }</article>`
            );
          })
          .join('') || empty('No items match this selection.')) +
        '</div>' +
        `<div class="actions">${page > 1 ? '<button id="prev" class="outline" data-msg>Previous page</button>' : ''}${page * 25 < data.total ? '<button id="more" class="outline" data-msg>Next page</button>' : ''}</div>`
    );
    formAction(
      '.searchbar',
      async (e) => {
        const d = new FormData(e.target);
        filter = d.get('collection');
        term = d.get('q');
        page = 1;
        await load();
      },
      root
    );
    action(
      '#prev',
      async () => {
        page--;
        await load();
      },
      root
    );
    action(
      '#more',
      async () => {
        page++;
        await load();
      },
      root
    );
    root.querySelectorAll('.entry').forEach((el) => {
      const id = Number(el.dataset.id);
      formAction(
        '.edit',
        async (e) => {
          await api('admin/item', { id, action: 'edit', ...Object.fromEntries(new FormData(e.target)) });
          await load();
        },
        el
      );
      el.querySelectorAll('[data-job]').forEach((btn) =>
        action(
          `[data-job="${btn.dataset.job}"]`,
          async () => {
            await api('admin/item', { id, action: btn.dataset.job });
            await load();
          },
          el
        )
      );
      el.querySelector('details.targets-panel')?.addEventListener('toggle', (e) => {
        if (e.currentTarget.open) expandedTargets.add(id);
        else expandedTargets.delete(id);
      });
      el.querySelectorAll('[data-target-action]').forEach((btn) =>
        action(
          `[data-target-id="${btn.dataset.targetId}"][data-target-action="${btn.dataset.targetAction}"]`,
          async () => {
            await api('admin/target', {
              id: Number(btn.dataset.targetId),
              action: btn.dataset.targetAction
            });
            await load();
          },
          el
        )
      );
    });
  }
  await load();
}
export async function admin(root) {
  const data = await api('library?manage=1');
  const chooser = `<select name="collection" required>${options(data.collections)}</select>`;
  render(
    root,
    heading(
      'Admin tools',
      '<a href="#manage" class="btn secondary" data-msg>Manage items &amp; jobs</a><a href="#feedback" class="btn secondary" data-msg>User feedback</a>'
    ) +
      `<div class="columns"><section class="panel"><h2 data-msg>Import learning items</h2>
    <form id="import">${field('Collection', chooser)}${field('Input format', '<select name="format"><option value="knowledge" data-msg>Knowledge · one item per line</option><option value="passage" data-msg>Passage · preserve line breaks</option><option value="classical" data-msg>Classical · YAML / JSON file</option><option value="csv" data-msg>Mixed items · CSV file</option></select>')}
    <div id="source-fields"></div><button class="accent" data-msg>Import items</button><p id="report" role="status"></p></form></section>
    <div class="stack"><section class="panel"><h2 data-msg>Collections</h2><form id="collection">${field('Edit collection', `<select name="id"><option value="" data-msg>Create new collection</option>${options(data.collections)}</select>`)}${field('Name', '<input name="name" maxlength="120" required>')}${field('Tags, comma separated', '<input name="tags">')}<button data-msg>Save collection</button></form></section>
    <section class="panel"><h2 data-msg>Create student</h2><form id="member">${field('Username', '<input name="username" autocomplete="off" required>')}${field('Display name', '<input name="nickname" required>')}${field('Initial password', '<input type="password" name="password" minlength="8" maxlength="128" autocomplete="new-password" required>')}<button data-msg>Create account</button></form></section></div></div>`
  );
  const input = root.querySelector('#import');
  function fields() {
    const fmt = input.elements.format.value;
    render(
      root.querySelector('#source-fields'),
      fmt === 'csv'
        ? field(
            'UTF-8 CSV file',
            '<span class="file-picker"><input type="file" name="file" accept=".csv,text/csv" required><span class="btn outline" data-msg>Choose file</span><small id="file-name" data-msg>No file selected</small></span>'
          ) +
            '<p class="muted" data-msg>Columns: type, text, title (optional), collection (optional ID). Quote multiline passages.</p>'
        : fmt === 'classical'
          ? field(
              'YAML / JSON file',
              '<span class="file-picker"><input type="file" name="file" accept=".yaml,.yml,.json,application/json,text/yaml" required><span class="btn outline" data-msg>Choose file</span><small id="file-name" data-msg>No file selected</small></span>'
            ) +
              '<p class="muted" data-msg>Upload a merged classical YAML/JSON item (or list of items) with translation and comprehension.</p>'
          : (fmt === 'passage'
              ? field('Title (optional)', '<input name="title" maxlength="240">') +
                '<div class="field-row">' +
                field('Author (optional)', '<input name="author" maxlength="120">') +
                field('Period (optional)', '<input name="period" maxlength="120">') +
                '</div>' +
                field('Source (optional)', '<input name="source" maxlength="120">')
              : '') +
              field(
                fmt === 'passage' ? 'Original passage' : 'Knowledge points',
                '<textarea name="text" rows="7" required></textarea>'
              )
    );
  }
  input.addEventListener('change', (event) => {
    if (event.target.name !== 'file') return;
    const filename = root.querySelector('#file-name');
    if (event.target.files.length) {
      delete filename.dataset.msg;
      filename.textContent = event.target.files[0].name;
    } else setMessage(filename, 'No file selected');
  });
  fields();
  input.elements.format.onchange = fields;
  formAction(
    '#import',
    async () => {
      const fmt = input.elements.format.value;
      let body;
      if (fmt === 'csv' || fmt === 'classical') {
        body = new FormData(input);
      } else {
        const raw = input.elements.text.value;
        const items =
          fmt === 'passage'
            ? (() => {
                const entry = { type: fmt, title: input.elements.title.value, text: raw };
                const attr = {};
                for (const key of ['author', 'period', 'source']) {
                  const val = input.elements[key]?.value.trim();
                  if (val) attr[key] = val;
                }
                if (Object.keys(attr).length) entry.attribution = attr;
                return [entry];
              })()
            : raw
                .split(/\r?\n/)
                .filter((s) => s.trim())
                .map((text) => ({ type: fmt, text }));
        body = { collection: input.elements.collection.value, items };
      }
      const result = await api('admin/import', body);
      setMessage(
        root.querySelector('#report'),
        fmt === 'classical'
          ? '{added} added · {updated} updated · {skipped} skipped · targets +{targets_added} / ~{targets_updated} / -{targets_archived}.'
          : '{added} queued for generation · {skipped} duplicates skipped.',
        result
      );
    },
    root
  );
  const cf = root.querySelector('#collection');
  cf.elements.id.onchange = () => {
    const c = data.collections.find((x) => x.id == cf.elements.id.value);
    cf.elements.name.value = c?.name || '';
    cf.elements.tags.value = c?.tags.join(', ') || '';
  };
  formAction(
    '#collection',
    async () => {
      const d = Object.fromEntries(new FormData(cf));
      d.tags = d.tags
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      await api('admin/collection', d);
      notify('Collection saved.');
      await admin(root);
    },
    root
  );
  formAction(
    '#member',
    async (e) => {
      const f = e.target;
      await api('admin/member', Object.fromEntries(new FormData(f)));
      f.reset();
      notify('Student account created.');
    },
    root
  );
}

function fbSnapshot(fb) {
  const s = fb.snapshot;
  const units =
    s.review?.units ?? s.round?.submissions?.find((x) => x.user_id === fb.user.id)?.units ?? [];
  const targetMeta = s.target
    ? `<div class="item-meta"><span class="tag">${dimensionLabel(s.target.dimension)}</span><span class="tag">${formatLabel(s.target.question_format || 'cloze')}</span><code>${esc(s.target.key || '')}</code></div>`
    : '';
  const bodyHtml =
    s.content && (s.content.answers || s.content.reference) ? back(s.content, units) : '';
  return (
    '<div class="snapshot-box">' +
    targetMeta +
    (s.content?.prompt ? `<p class="source">${promptHtml(s.content)}</p>` : '') +
    bodyHtml +
    (s.item?.text ? `<h3 data-msg>Source text</h3><p class="source">${esc(s.item.text)}</p>` : '') +
    (fb.audio_available ? `<audio controls preload="none" src="${fb.audio_url}"></audio>` : '') +
    `<details><summary data-msg>Debug snapshot</summary><pre>${esc(JSON.stringify(s, null, 2))}</pre></details>` +
    '</div>'
  );
}

function fbCard(fb) {
  const resolved = fb.status === 'resolved';
  const ref =
    fb.scene === 'study'
      ? msg('Card {n}', { n: fb.card_id }) +
        (fb.review_id ? ' · ' + msg('Review {n}', { n: fb.review_id }) : '')
      : msg('Duel {n}', { n: fb.duel_id }) + ' · ' + msg('Round {n}', { n: fb.round_number });
  const tags =
    `<span class="tag" data-msg>${esc(fb.scene === 'study' ? 'Study' : 'Duel')}</span>` +
    fb.categories
      .map((c) => `<span class="tag" data-msg>${esc(c === 'question' ? 'Question' : 'Grading')}</span>`)
      .join('') +
    `<span class="tag status-tag" data-msg>${esc(resolved ? 'Resolved' : 'Open')}</span>`;
  const pills = fb.reasons
    .map((r) => `<span class="chip reason">${msg(REASON_LABELS[r] || r)}</span>`)
    .join('');
  return (
    `<article class="fb-card panel${resolved ? ' resolved' : ''}" data-id="${fb.id}">` +
    `<div class="row-between"><div class="tags">${tags}</div><button class="outline" data-toggle data-msg>${resolved ? 'Reopen' : 'Mark resolved'}</button></div>` +
    `<small class="meta">#${fb.id} · ${esc(fb.user.name)} · ${dateLabel(fb.created_at, 'datetime')} · ${ref}</small>` +
    `<div class="chips">${pills}</div>` +
    fbSnapshot(fb) +
    '</article>'
  );
}

export async function feedbackAdmin(root) {
  // The query that produced the rows on screen. Requests carry a candidate
  // query; it is only committed (and rendered) once the request succeeds, so
  // a failed load can neither lose filters nor skip a page on retry.
  const committed = { page: 1, scene: '', category: '', reason: '', status: '' };
  let loads = 0;
  // The seq of the last successfully rendered list response: a response may
  // redraw only when it is newer, so a failed newer read (e.g. a failed
  // Apply) cannot discard an older in-flight reconciliation for the still
  // committed query, while a successful newer filter/page always wins.
  let committedSeq = 0;
  // The in-flight list request: a background refresh — a status write —
  // waits for it to settle (not succeed: a failed user read keeps its own
  // error notice) and then re-requests the currently committed query, so a
  // saved status is reconciled onto the view without discarding anything.
  let inflight = null;
  const filterBar = (q) =>
    '<form class="searchbar panel">' +
    field('Scene', `<select name="scene"><option value="" data-msg>All scenes</option><option value="study"${q.scene === 'study' ? ' selected' : ''} data-msg>Study</option><option value="duel"${q.scene === 'duel' ? ' selected' : ''} data-msg>Duel</option></select>`) +
    field('Category', `<select name="category"><option value="" data-msg>All categories</option><option value="question"${q.category === 'question' ? ' selected' : ''} data-msg>Question</option><option value="grading"${q.category === 'grading' ? ' selected' : ''} data-msg>Grading</option></select>`) +
    field('Reason', '<select name="reason"><option value="" data-msg>All reasons</option>' + FEEDBACK_REASONS.map((r) => `<option value="${r.code}"${q.reason === r.code ? ' selected' : ''} data-msg>${esc(r.label)}</option>`).join('') + '</select>') +
    field('Status', `<select name="status"><option value="" data-msg>All statuses</option><option value="open"${q.status === 'open' ? ' selected' : ''} data-msg>Open</option><option value="resolved"${q.status === 'resolved' ? ' selected' : ''} data-msg>Resolved</option></select>`) +
    '<button data-msg>Apply filters</button></form>';
  async function load(requested) {
    const mine = ++loads;
    const run = doLoad(requested, mine);
    inflight = run;
    try {
      await run;
    } finally {
      if (inflight === run) inflight = null;
    }
  }
  // The list request itself. The background refresh waits for the in-flight
  // user request before starting, so the two can never interleave.
  async function doLoad(requested, mine) {
    const data = await api('admin/feedback?' + new URLSearchParams(requested));
    if (mine <= committedSeq) return; // a newer load already rendered
    Object.assign(committed, requested);
    committedSeq = mine;
    render(
      root,
      heading('User feedback', '<a class="btn secondary" href="#admin" data-msg>Admin tools</a>') +
        `<p class="intro"><span class="meta">${msg('{count} / {total}', { count: data.feedback.length, total: data.total })}</span> <code class="cli-hint">python manage.py export_feedback --output ./feedback-dump</code></p>` +
        filterBar(committed) +
        '<div class="list">' +
        (data.feedback.map(fbCard).join('') || empty('No feedback matches these filters.')) +
        '</div>' +
        `<div class="actions">${committed.page > 1 ? '<button id="prev" class="outline" data-msg>Previous page</button>' : ''}${committed.page * 25 < data.total ? '<button id="more" class="outline" data-msg>Next page</button>' : ''}</div>`
    );
    formAction(
      '.searchbar',
      async (e) => {
        await load({ ...committed, ...Object.fromEntries(new FormData(e.target)), page: 1 });
      },
      root
    );
    action('#prev', async () => { await load({ ...committed, page: committed.page - 1 }); }, root);
    action('#more', async () => { await load({ ...committed, page: committed.page + 1 }); }, root);
    root.querySelectorAll('.fb-card').forEach((el) => {
      action(
        '[data-toggle]',
        async () => {
          const status = el.classList.contains('resolved') ? 'open' : 'resolved';
          await api(`admin/feedback/${el.dataset.id}/status`, { status });
          while (inflight) await inflight.catch(() => {});
          await load({ ...committed });
        },
        el
      );
    });
  }
  await load({ ...committed });
}
