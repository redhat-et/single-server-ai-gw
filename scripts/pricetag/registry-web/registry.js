'use strict';
(() => {
  let bearer = '';
  const $ = id => document.getElementById(id);
  const status = text => { $('status').textContent = text; };
  async function api(method, path, value) {
    if (!bearer) throw new Error('Connect with an operator token first.');
    const response = await fetch(path, {method, credentials: 'omit', cache: 'no-store',
      headers: {Authorization: `Bearer ${bearer}`, 'Content-Type': 'application/json'},
      body: value === undefined ? undefined : JSON.stringify(value)});
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || 'Operation failed.');
    return body;
  }
  async function refresh() {
    const body = await api('GET', '/api/v1/models');
    $('models').replaceChildren();
    for (const model of body.models) {
      const row = document.createElement('div');
      const text = document.createElement('p');
      text.textContent = `${model.id} → ${model.model} (${model.endpoint}) · context ${model.context} · output ${model.output}`;
      const remove = document.createElement('button');
      remove.textContent = 'Remove';
      remove.addEventListener('click', () => run(async () => {
        if (!confirm(`Remove ${model.id} from routing? Historical prices remain.`)) return;
        await api('DELETE', `/api/v1/models/${encodeURIComponent(model.id)}`);
        await refresh(); status('Model removed.');
      }));
      const edit = document.createElement('button');
      edit.textContent = 'Edit';
      edit.addEventListener('click', () => {
        for (const [name, value] of Object.entries(model)) $('definition').elements.namedItem(name).value = value;
      });
      row.append(text, edit, remove); $('models').append(row);
    }
  }
  async function run(action) {
    try { status('Working…'); await action(); }
    catch (error) { status(error.message); }
  }
  $('auth').addEventListener('submit', event => {
    event.preventDefault(); bearer = $('token').value; $('token').value = '';
    run(async () => { await refresh(); status('Connected. Token stays in memory until disconnect or reload.'); });
  });
  $('disconnect').addEventListener('click', () => { bearer = ''; $('token').value = ''; $('models').replaceChildren(); status('Disconnected.'); });
  $('refresh').addEventListener('click', () => run(async () => { await refresh(); status('Refreshed.'); }));
  $('definition').addEventListener('submit', event => {
    event.preventDefault();
    const value = Object.fromEntries(new FormData(event.target));
    for (const key of ['context', 'output', 'input_usd_per_million', 'output_usd_per_million']) value[key] = Number(value[key]);
    run(async () => { await api('POST', '/api/v1/models', value); await refresh(); status('Model registered and gateway activated.'); });
  });
})();
