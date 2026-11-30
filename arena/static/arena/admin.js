import {
  api,
  esc,
  heading,
  kind,
  field,
  empty,
  formAction,
  action,
  notify,
  back,
  blank
} from './core.js';

import { render, msg, setMessage } from './i18n.js';

function options(rows, id) {
  return rows
    .map((c) => `<option value="${c.id}" ${c.id === id ? 'selected' : ''}>${esc(c.name)}</option>`)
    .join('');
}
export async function library(root, manage = false, initial = '') {
  let page = 1,
    filter = initial,
    term = '';
  async function load() {
    const qs = new URLSearchParams({ page, collection: filter, q: term, manage: manage ? '1' : '0' });
    const data = await api('library?' + qs);
    render(
      root,
      heading(
        manage ? 'Manage library' : 'Library',
        manage
          ? '<a class="btn secondary" href="#admin" data-msg>Admin tools</a>'
          : filter
            ? '<a class="btn accent" href="#study/' +
              Number(filter) +
              '" data-msg>Study this collection</a>'
            : ''
      ) +
        `<form class="searchbar panel"><label class="field"><span data-msg>Search items</span><input type="search" name="q" value="${esc(term)}"></label>${field('Collection', `<select name="collection"><option value="" data-msg>All collections</option>${options(data.collections, Number(filter))}</select>`)}<button data-msg>Apply filters</button></form><div class="section-head"><h2 data-msg>Learning items</h2><span class="meta">${msg('{count} items', { count: data.total })}</span></div><div class="list">` +
        (data.items
          .map(
            (i) =>
              `<article class="entry panel" data-id="${i.id}"><div class="row-between"><span class="eyebrow">${kind(i.type)} · ${esc(i.collection_name)}</span><span class="tag">${msg(i.archived ? 'Archived' : i.ready ? 'Ready' : i.job?.state === 'failed' ? 'Failed' : 'Preparing')}</span></div>${i.title ? `<h3>${esc(i.title)}</h3>` : ''}<p class="source">${esc(i.text)}</p>${
                manage
                  ? `<small>${msg('Generation')} · ${msg(i.job?.state || '—')} ${i.job?.error ? msg(i.job.error) : ''}</small>
       ${i.card ? `<details><summary data-msg>Preview active card</summary><p class="source">${blank(i.card.prompt)}</p>${back(i.card)}</details>` : ''}
       ${i.archived ? '' : `<details><summary data-msg>Edit item</summary><form class="edit">${field('Collection', '<select name="collection">' + options(data.collections, i.collection) + '</select>')}${field('Title', '<input name="title" maxlength="240" value="' + esc(i.title) + '">')}${field('Source text', '<textarea rows="4" name="text" required>' + esc(i.text) + '</textarea>')}<p class="muted" data-msg>Edits keep review history. For a different learning goal, archive this item and import a new one.</p><button data-msg>Save and regenerate</button></form></details>`}
       <div class="actions">${i.archived ? '<button class="outline" data-job="restore" data-msg>Restore</button>' : '<button class="secondary" data-job="refresh" data-msg>Generate new card</button><button class="outline danger" data-job="archive" data-msg>Archive</button>'}</div>`
                  : ''
              }</article>`
          )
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
      '<a href="#manage" class="btn secondary" data-msg>Manage items &amp; jobs</a>'
    ) +
      `<div class="columns"><section class="panel"><h2 data-msg>Import learning items</h2>
    <form id="import">${field('Collection', chooser)}${field('Input format', '<select name="format"><option value="knowledge" data-msg>Knowledge · one item per line</option><option value="passage" data-msg>Passage · preserve line breaks</option><option value="csv" data-msg>Mixed items · CSV file</option></select>')}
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
        : (fmt === 'passage' ? field('Title (optional)', '<input name="title" maxlength="240">') : '') +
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
      if (fmt === 'csv') {
        body = new FormData(input);
      } else {
        const raw = input.elements.text.value;
        const items =
          fmt === 'passage'
            ? [{ type: fmt, title: input.elements.title.value, text: raw }]
            : raw
                .split(/\r?\n/)
                .filter((s) => s.trim())
                .map((text) => ({ type: fmt, text }));
        body = { collection: input.elements.collection.value, items };
      }
      const result = await api('admin/import', body);
      setMessage(
        root.querySelector('#report'),
        '{added} queued for generation · {skipped} duplicates skipped.',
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
