// Shared multi-keyword filter logic (client-side) — same
// semantics as on the server (services/task_filter.py): all
// whitespace-separated terms must occur somewhere as a substring
// (AND combination, case-insensitive).

function multiKeywordTerms(filterText) {
  return String(filterText || '').toLowerCase().split(/\s+/).filter(Boolean);
}

function multiKeywordMatches(text, filterText) {
  const terms = multiKeywordTerms(filterText);
  if (!terms.length) return true; // empty search field = no filter
  if (!text) return false;
  const t = String(text).toLowerCase();
  return terms.every(term => t.includes(term));
}

// ─── Show/hide filter panel ────────────────────────────
// The toggle button shows and hides the panel (hidden class).
function initFilterToggle(btn, panel) {
  btn.addEventListener('click', () => {
    const open = panel.classList.toggle('hidden') === false;
    btn.setAttribute('aria-expanded', String(open));
  });
}

// ─── Filter chips (facets) ─────────────────────────────────
// groups: [{ id, label, multi, values: [{ value, label }] }]
// Within a group OR, between groups AND.
//   multi: false → single-select toggle (click activates, another click
//                  deactivates, click on another value switches)
//   multi: true  → toggle per value
// row (optional): groups with the same row ID share a row
// (the label of the first group of the row is shown).
// initial (optional): { [groupId]: string[] } — pre-activated values
// (e.g. from the URL).
// Returns { get, set, setMany, clear, hasActive }:
//   get()        → { [groupId]: string[] } (active values)
//   clear()      → deactivate all chips (+ onChange)
//   hasActive()  → true if at least one chip is active
function initFilterChips(container, groups, onChange, initial) {
  const state = {};
  const buttons = [];
  const rows = {};
  container.innerHTML = '';
  for (const g of groups) {
    state[g.id] = new Set();
    if (initial && initial[g.id]) {
      for (const v of g.values) {
        if (initial[g.id].includes(v.value)) state[g.id].add(v.value);
      }
    }
    const rowKey = g.row || g.id;
    let row = rows[rowKey];
    if (!row) {
      row = document.createElement('div');
      row.className = 'filter-chip-row';
      if (g.label) {
        const lab = document.createElement('span');
        lab.className = 'filter-chip-label';
        lab.textContent = g.label;
        row.appendChild(lab);
      }
      rows[rowKey] = row;
      container.appendChild(row);
    }
    for (const v of g.values) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'filter-chip';
      b.textContent = v.label;
      b.dataset.group = g.id;
      b.dataset.value = v.value;
      b.addEventListener('click', () => {
        const set = state[g.id];
        if (set.has(v.value)) set.delete(v.value);
        else if (g.multi) set.add(v.value);
        else { set.clear(); set.add(v.value); }
        sync();
      });
      row.appendChild(b);
      buttons.push(b);
    }
  }

  function paint() {
    for (const b of buttons) {
      b.classList.toggle('active', state[b.dataset.group].has(b.dataset.value));
    }
  }

  function sync() {
    paint();
    if (onChange) onChange();
  }

  paint(); // make initial state (e.g. from URL) visible

  return {
    get: () => Object.fromEntries(Object.entries(state).map(([k, s]) => [k, [...s]])),
    // Set the group to exactly these values (empty = none active) — triggers onChange
    set: (groupId, values) => {
      const s = state[groupId];
      if (!s) return;
      s.clear();
      for (const v of values) s.add(v);
      sync();
    },
    // Set several groups at once ({ [groupId]: string[] }) — a single onChange
    setMany: (map) => {
      for (const [groupId, values] of Object.entries(map)) {
        const s = state[groupId];
        if (!s) continue;
        s.clear();
        for (const v of values) s.add(v);
      }
      sync();
    },
    clear: syncClear,
    hasActive: () => Object.values(state).some(s => s.size > 0),
  };

  function syncClear() {
    Object.values(state).forEach(s => s.clear());
    sync();
  }
}
