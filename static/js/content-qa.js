/*
 * Questions + private notes/highlights on course content (script, slides).
 *
 * Shared code for templates/course/script.html and slides_present.html.
 * HTML/CSS (buttons + dialogs): templates/partials/content_qa.html.
 * Classic script (global functions sq…, sn…): the pages call among others
 * sqLoad, sqOpenDialog, sqApplyMarks, sqApplyMarksToRoot, sqScrollToQuestion.
 *
 * The page defines a global QA_CFG BEFORE qaInit():
 *   me                         current user {name, role, avatar}
 *   keyPrefix                  localStorage prefix ('aicampus-script' …)
 *   listQuery                  query for GET lists ('' | '?deck_id=5')
 *   inContent / ofContent      texts ("in the script" / "about the script")
 *   readingRoot()              element with the content (selection, clicks)
 *   selectionTarget(range)     → {root, key, ctx, label} | null
 *                              root = content root for the text map,
 *                              ctx = API fields (section_id | deck_id, slide_*)
 *   defaultCtx()               API fields without selection (optional)
 *   forEachRoot(fn(el, key))   all currently rendered content roots
 *   itemKey(item)              root key of a question/note (null = all)
 *   canJump(item), itemLabel(item), sortKey(item) → number array
 *   jumpTo(item, kind)         jump to the location (kind 'sq' | 'sn')
 *   iconContainer(root, mark)  container for the 📝 margin icon of a highlight (or null)
 *   enabled(kind)              layer on? kind 'sq' | 'sn', without = either one
 *                              (optional; slides: key M / overview buttons)
 *   keepOpenSelector           clicks on this do not close a dialog (optional)
 */

let sqMe = null; // current user (QA_CFG.me, set in qaInit)

const SQ_ROLE_STYLES = {
  PROF: 'bg-red-100 text-red-700',
  TUTOR: 'bg-blue-100 text-blue-700',
  STUDENT: 'bg-green-100 text-green-700',
  ADMIN: 'bg-yellow-100 text-yellow-800',
  LLM: 'bg-purple-100 text-purple-700',
};

let sqData = [];        // questions (newest first)
let sqSelection = null; // { quote, quoteCtx, quoteOff, quotePos, key, ctx, label }
let sqLoaded = false;
let sqPolling = false;
let sqActiveTab = 'mine'; // active tab ('mine' | 'all') – controls the highlight mode
let sqSeenAt = null; // read time (ms) for the red number on the "?" button
let sqFilter = 'all'; // status filter of the question list ('all' | 'open' | 'addressed')

const sqDialog = document.getElementById('sq-dialog');
// localStorage keys per page (script/slides) and course
function sqKey(name) { return QA_CFG.keyPrefix + '-' + name + '-' + courseId; }
// Private notes (own dialog, yellow) — logic below under "Notes"
let snData = [];
const snDialog = document.getElementById('sn-dialog');

function sqEscapeHtml(s) {
  return (s || '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function sqTimeLabel(iso) {
  const d = new Date(iso);
  const time = d.toLocaleTimeString(uiLang, { hour: '2-digit', minute: '2-digit' });
  if (d.toDateString() === new Date().toDateString()) return time;
  return d.toLocaleDateString(uiLang, { day: '2-digit', month: '2-digit', year: 'numeric' }) + ' ' + time;
}

function sqAvatarHtml(u, sizeCls) {
  const size = sizeCls || 'w-8 h-8';
  if (u.avatar) return `<img src="${u.avatar}" alt="" class="${size} rounded-full object-cover shrink-0">`;
  const isLLM = u.role === 'LLM';
  // Emoji large enough to fill the disc like a photo
  const emojiCls = size === 'w-7 h-7' ? 'text-base' : 'text-lg';
  return `<div class="${size} rounded-full ${isLLM ? 'bg-purple-100' : 'bg-gray-200'} flex items-center justify-center shrink-0 ${emojiCls}">${isLLM ? '🤖' : '👤'}</div>`;
}

// Status chip: a dropdown for the asker/staff (open / addressed),
// otherwise a plain display chip — color-coded like the role dropdowns.
function sqStatusBadge(q) {
  const addressed = q.status === 'addressed';
  if (!q.can_set_status) {
    return addressed
      ? '<span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-green-100 text-green-700 shrink-0">' + _('addressed') + '</span>'
      : '<span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-yellow-100 text-yellow-700 shrink-0">' + _('open') + '</span>';
  }
  const colors = addressed ? 'bg-green-50 border-green-200 text-green-700' : 'bg-yellow-50 border-yellow-200 text-yellow-700';
  return `<select class="sq-status-select border rounded px-1.5 py-0.5 text-[10px] font-bold shrink-0 focus:outline-none focus:ring-2 focus:ring-blue-500 ${colors}" data-id="${q.id}" title="${_('Change status (open / addressed)')}">` +
    `<option value="open"${addressed ? '' : ' selected'}>${_('open')}</option>` +
    `<option value="addressed"${addressed ? ' selected' : ''}>${_('addressed')}</option>` +
    `</select>`;
}

// ─── Load + render ────────────────────────────────────────────
async function sqLoad() {
  try {
    const res = await fetch(`/api/courses/${courseId}/script-questions${QA_CFG.listQuery || ''}`, { credentials: "same-origin" });
    if (!res.ok) return;
    sqData = await res.json();
  } catch {
    return; // no network — next poll
  }
  const mineBody = document.getElementById('sq-body-mine');
  const allBody = document.getElementById('sq-body-all');
  if (!sqTabHasDirtyInput(mineBody)) await sqRenderTab('mine');
  if (!sqTabHasDirtyInput(allBody)) await sqRenderTab('all');
  sqApplyMarks();
  sqUpdateBadge();
}

// ─── Unread count on the "?" button ───────────────────────────
// New = questions from others (without answers) since the dialog was last opened
// (timestamp in the DB → across devices). No number while the dialog is open.
async function sqMarkSeen(init = false) {
  const q = QA_CFG.listQuery || '';
  try {
    const res = await fetch(`/api/courses/${courseId}/script-questions/seen${q}${init ? (q ? '&' : '?') + 'init=true' : ''}`,
      { method: 'POST', credentials: 'same-origin' });
    if (res.ok) sqSeenAt = Date.parse((await res.json()).seen_at);
  } catch { /* no network — number stays */ }
  sqUpdateBadge();
}

function sqUpdateBadge() {
  let n = 0;
  if (sqSeenAt !== null && sqDialog.classList.contains('hidden')) {
    const isNew = (x) => !x.is_mine && Date.parse(x.created_at) > sqSeenAt;
    n = sqData.filter(isNew).length;
  }
  // "?" button + possibly the presentation overview toggle (even if grayed out)
  document.querySelectorAll('.sq-unread-badge').forEach((badge) => {
    badge.textContent = n > 99 ? '99+' : String(n);
    badge.classList.toggle('hidden', n === 0);
    badge.classList.toggle('flex', n > 0);
  });
}

// Re-render the tab only if no entered text would be lost there
function sqTabHasDirtyInput(tabEl) {
  if (!tabEl) return true;
  return Array.from(tabEl.querySelectorAll('input, textarea')).some((el) => el.value.trim().length > 0);
}

async function sqRenderTab(which) {
  const list = which === 'mine' ? document.getElementById('sq-body-mine') : document.getElementById('sq-body-all');
  let items = which === 'mine' ? sqData.filter((q) => q.is_mine) : sqData;
  if (sqFilter !== 'all') items = items.filter((q) => q.status === sqFilter);
  // Unchanged data (polling, reopening) → keep the DOM: a re-render would
  // interrupt a running scroll and shift the scroll position
  const sig = JSON.stringify([sqFilter, items]);
  if (list.dataset.sig === sig) return;
  list.dataset.sig = sig;
  if (!items.length) {
    const hasAny = which === 'mine' ? sqData.some((q) => q.is_mine) : sqData.length > 0;
    list.innerHTML = hasAny && sqFilter !== 'all'
      ? '<p class="text-center text-sm text-gray-400 py-6">' + _('No questions with this status.') + '</p>'
      : which === 'mine'
        ? `<p class="text-center text-sm text-gray-400 py-6">${_("You haven't asked any questions yet.")}<br>${_('Select text {where} and write the question below — or simply ask directly.', { where: QA_CFG.inContent })}</p>`
        : `<p class="text-center text-sm text-gray-400 py-6">${_('No questions {about} yet.', { about: QA_CFG.ofContent })}</p>`;
    return;
  }
  // Build off-DOM, then swap at once (otherwise the list collapses meanwhile
  // and the scroll position jumps)
  const frag = document.createDocumentFragment();
  for (const q of items) frag.appendChild(await sqThreadEl(q));
  const scrollTop = list.scrollTop;
  list.replaceChildren(frag);
  list.scrollTop = scrollTop;
}

async function sqThreadEl(q) {
  const el = document.createElement('div');
  el.className = 'sq-thread group bg-white rounded-xl border border-gray-200 p-3';
  el.dataset.sqId = String(q.id);
  const roleClass = SQ_ROLE_STYLES[q.student.role] || 'bg-gray-100 text-gray-600';
  const jumpable = QA_CFG.canJump(q);
  const jumpCls = jumpable ? ' cursor-pointer transition' : '';
  const jumpTitle = jumpable ? ' title="' + _('Jump to location') + '"' : '';
  // Anonymous question: for everyone (also the author — their payload
  // still has the real data) 👤 avatar + "anonymous". Toggleable only by the
  // author: hovering avatar, name OR role shows a
  // 🎭 overlay on the avatar, click toggles.
  const isAnon = !!q.student.anonymous;
  const avatarHtml = sqAvatarHtml(isAnon ? { avatar: null, role: 'STUDENT' } : q.student, 'w-8 h-8');
  // Own question: no title on the name (otherwise the real name
  // would be shown twice as a tooltip) — the wrapper title "Anonymize
  // — hide name" applies to avatar, name and role.
  const nameHtml = isAnon
    ? '<span class="text-sm font-semibold text-gray-500 min-w-0 truncate">' + _('anonymous') + '</span>'
    : `<span class="text-sm font-semibold text-gray-800 min-w-0 truncate"${q.student.can_toggle_anonymous ? '' : ` title="${sqEscapeHtml(q.student.name)}"`}>${sqEscapeHtml(q.student.name)}</span>`;
  const chipHtml = isAnon
    ? '<span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-gray-100 text-gray-500 shrink-0">' + _('anonymous') + '</span>'
    : `<span class="px-1.5 py-0.5 rounded text-[10px] font-bold ${roleClass} shrink-0">${sqEscapeHtml(q.student.role)}</span>`;
  let identityHtml;
  if (q.student.can_toggle_anonymous) {
    const t = isAnon ? _('De-anonymize — make name visible again') : _('Anonymize — hide name');
    identityHtml = `<div class="sq-anon-toggle flex items-center gap-2 cursor-pointer select-none" data-id="${q.id}" title="${t}"><div class="sq-anon-avatar relative shrink-0">${avatarHtml}<div class="sq-anon-avatar-overlay absolute inset-0 rounded-full bg-black/50 flex items-center justify-center text-sm">🎭</div></div>${nameHtml}${chipHtml}</div>`;
  } else {
    identityHtml = `${avatarHtml}${nameHtml}${chipHtml}`;
  }
  el.innerHTML = `
    <div class="flex items-center gap-2 flex-wrap">
      ${identityHtml}
      ${sqStatusBadge(q)}
      <span class="text-[11px] text-gray-400 ml-auto shrink-0">${sqTimeLabel(q.created_at)}</span>
      ${q.can_delete ? `<button type="button" class="sq-delete opacity-0 group-hover:opacity-100 text-gray-300 hover:text-red-500 transition text-sm leading-none shrink-0" data-id="${q.id}" title="${_('Delete question')}">✕</button>` : ''}
    </div>
    ${QA_CFG.itemLabel(q) ? `<div class="mt-1.5"><span class="px-1.5 py-0.5 rounded bg-gray-100 text-[10px] font-semibold text-gray-500">${sqEscapeHtml(QA_CFG.itemLabel(q))}</span></div>` : ''}
    ${q.quote ? `<div class="sq-quote-block mt-2 bg-blue-50 border-l-4 border-blue-300 rounded-r-lg px-2.5 py-1.5 text-xs text-gray-600 break-words${jumpCls} hover:bg-blue-100"${jumpTitle}>📖 „${sqEscapeHtml(q.quote)}“</div>` : ''}
    <div class="sq-question-text mt-1.5 text-sm text-gray-800 break-words${jumpCls} hover:text-blue-700"${jumpTitle}></div>
    <div class="sq-responses"></div>
    <div class="mt-2 flex items-center gap-2">
      <textarea rows="1" maxlength="8000" placeholder="${_('Answer… (Markdown & LaTeX)')}" class="sq-answer-input flex-1 min-w-0 border border-gray-300 rounded-lg px-3 py-1.5 text-sm resize-none focus:outline-none focus:ring-2 focus:ring-blue-500"></textarea>
      <button type="button" class="sq-answer-send shrink-0 w-9 h-9 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-lg flex items-center justify-center transition" data-id="${q.id}" title="${_('Send answer')}">➤</button>
    </div>
  `;
  // Question: markdown + LaTeX (breaks: line breaks are kept);
  // fallback: raw text on renderer error. The click target (jump) stays
  // the container — the rendering only replaces its content.
  const qTextEl = el.querySelector('.sq-question-text');
  await renderMarkdown(q.question || '', qTextEl, { breaks: true }).catch((e) => {
    console.warn('Failed to render question markdown:', e);
    qTextEl.textContent = q.question;
  });
  const respList = el.querySelector('.sq-responses');
  for (const r of q.responses) respList.appendChild(await sqResponseEl(r));
  if (jumpable) {
    // Click on question or quote → jump to the highlighted location
    // (slides: also questions without a quote → no quote block present)
    el.querySelectorAll('.sq-quote-block, .sq-question-text')
      .forEach((x) => x.addEventListener('click', () => sqScrollToQuestion(q)));
  }
  return el;
}

async function sqResponseEl(r) {
  const el = document.createElement('div');
  el.className = 'sq-response flex gap-2.5 mt-2';
  const roleClass = SQ_ROLE_STYLES[r.role] || 'bg-gray-100 text-gray-600';
  el.innerHTML = `
    ${sqAvatarHtml(r, 'w-8 h-8')}
    <div class="flex-1 min-w-0">
      <div class="flex items-center gap-2 flex-wrap">
        <span class="text-xs font-semibold text-gray-700">${sqEscapeHtml(r.name)}</span>
        <span class="px-1.5 py-0.5 rounded text-[10px] font-bold ${roleClass}">${sqEscapeHtml(r.role)}</span>
        <span class="text-[11px] text-gray-400">${sqTimeLabel(r.created_at)}</span>
      </div>
      <div class="sq-md markdown-preview mt-0.5 text-sm text-gray-700"></div>
    </div>
  `;
  await renderMarkdown(r.content || '', el.querySelector('.sq-md'), { breaks: true });
  return el;
}

async function sqTempThreadEl(tempId, question, selection) {
  const el = document.createElement('div');
  el.className = 'sq-thread bg-white rounded-xl border border-blue-200 p-3';
  el.dataset.sqId = tempId;
  const roleClass = SQ_ROLE_STYLES[sqMe.role] || 'bg-gray-100 text-gray-600';
  const isAnon = sqAnonOn();
  el.innerHTML = `
    <div class="flex items-center gap-2 flex-wrap">
      ${isAnon ? sqAvatarHtml({ avatar: null, role: 'STUDENT' }, 'w-8 h-8') : sqAvatarHtml(sqMe, 'w-8 h-8')}
      <span class="text-sm font-semibold ${isAnon ? 'text-gray-500' : 'text-gray-800'}">${isAnon ? _('anonymous') : sqEscapeHtml(sqMe.name)}</span>
      <span class="px-1.5 py-0.5 rounded text-[10px] font-bold ${isAnon ? 'bg-gray-100 text-gray-500' : roleClass}">${isAnon ? _('anonymous') : sqEscapeHtml(sqMe.role)}</span>
      <span class="text-[11px] text-gray-400 ml-auto shrink-0">${_('just now')}</span>
    </div>
    ${selection && selection.quote ? `<div class="mt-2 bg-blue-50 border-l-4 border-blue-300 rounded-r-lg px-2.5 py-1.5 text-xs text-gray-600 break-words">📖 „${sqEscapeHtml(selection.quote)}“${selection.label ? ` <span class="text-gray-400">— ${sqEscapeHtml(selection.label)}</span>` : ''}</div>` : ''}
    <div class="sq-temp-question mt-1.5 text-sm text-gray-800 break-words"></div>
  `;
  const qEl = el.querySelector('.sq-temp-question');
  await renderMarkdown(question, qEl, { breaks: true }).catch((e) => {
    console.warn('Failed to render question markdown:', e);
    qEl.textContent = question;
  });
  return el;
}

// ─── Ask a new question (optimistic temp thread) ──────────────
async function sqSend() {
  const input = document.getElementById('sq-input');
  const question = input.value.trim();
  if (!question) return;
  input.value = '';
  input.style.height = '86px';

  const list = document.getElementById('sq-body-mine');
  const tempId = 'temp-' + Date.now();
  const empty = list.querySelector('p');
  if (empty) empty.remove();
  list.prepend(await sqTempThreadEl(tempId, question, sqSelection));
  sqSwitchTab('mine');

  // The AI answer arrives asynchronously in the background and appears via polling.
  try {
    const res = await fetch(`/api/courses/${courseId}/script-questions`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...sqSelPayload(),
        question,
        is_anonymous: sqAnonOn(),
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      showToast(data.detail || _('Question could not be sent.'), 'error');
      const tmp = list.querySelector(`[data-sq-id="${tempId}"]`);
      if (tmp) tmp.remove();
    }
  } catch (err) {
    showToast(_('Error: {message}', { message: err.message }), 'error');
    const tmp = list.querySelector(`[data-sq-id="${tempId}"]`);
    if (tmp) tmp.remove();
  } finally {
    sqSelection = null;
    sqUpdateQuoteChip();
    await sqLoad();
  }
}

// ─── Reply + delete (event delegation in both tabs) ───────────
// Reply textarea grows with its content (max. 120 px) — like the
// question input.
function sqAnswerGrow(input) {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
}
for (const container of [document.getElementById('sq-body-mine'), document.getElementById('sq-body-all')]) {
  // Auto-grow of the reply textareas (event delegation: threads are
  // rebuilt dynamically)
  container.addEventListener('input', (e) => {
    if (e.target.classList && e.target.classList.contains('sq-answer-input')) sqAnswerGrow(e.target);
  });
  // Status dropdown (open / addressed) — the chip itself is the select
  container.addEventListener('change', async (e) => {
    const sel = e.target.closest('.sq-status-select');
    if (!sel) return;
    const prev = sel.value;
    try {
      const res = await fetch('/api/script-questions/' + sel.dataset.id, {
        method: 'PATCH',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: sel.value }),
      });
      if (res.ok) {
        await sqLoad();
      } else {
        const data = await res.json().catch(() => ({}));
        sel.value = prev;
        showToast(data.detail || _('Status could not be changed.'), 'error');
      }
    } catch (err) {
      sel.value = prev;
      showToast(_('Error: {message}', { message: err.message }), 'error');
    }
  });
  container.addEventListener('click', async (e) => {
    const anonBtn = e.target.closest('.sq-anon-toggle');
    if (anonBtn) {
      const qid = anonBtn.dataset.id;
      const q = sqData.find((x) => String(x.id) === qid);
      if (!q) return;
      const next = !q.student.anonymous;
      try {
        const res = await fetch('/api/script-questions/' + qid, {
          method: 'PATCH',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ is_anonymous: next }),
        });
        if (res.ok) {
          await sqLoad();
        } else {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || _('Anonymity could not be changed.'), 'error');
        }
      } catch (err) {
        showToast(_('Error: {message}', { message: err.message }), 'error');
      }
      return;
    }
    const delBtn = e.target.closest('.sq-delete');
    if (delBtn) {
      if (!confirm(_('Really delete this question including all answers?'))) return;
      try {
        const res = await fetch('/api/script-questions/' + delBtn.dataset.id, {
          method: 'DELETE',
          credentials: 'same-origin',
        });
        if (res.ok) {
          await sqLoad();
        } else {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || _('Delete failed.'), 'error');
        }
      } catch (err) {
        showToast(_('Error: {message}', { message: err.message }), 'error');
      }
      return;
    }
    const sendBtn = e.target.closest('.sq-answer-send');
    if (!sendBtn) return;
    const row = sendBtn.closest('.sq-thread');
    const input = row ? row.querySelector('.sq-answer-input') : null;
    if (!input) return;
    const content = input.value.trim();
    if (!content) return;
    input.value = '';
    input.style.height = 'auto';
    // Note: the server checks in the background whether the AI should
    // answer the message (follow-up question to it, …) — the answer may appear
    // shortly after via polling, without blocking the input.
    try {
      const res = await fetch(`/api/script-questions/${sendBtn.dataset.id}/responses`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content }),
      });
      if (res.ok) {
        await sqLoad();
      } else {
        const data = await res.json().catch(() => ({}));
        showToast(data.detail || _('Answer could not be sent.'), 'error');
        input.value = content;
        input.style.height = 'auto';
      }
    } catch (err) {
      showToast(_('Error: {message}', { message: err.message }), 'error');
      input.value = content;
      input.style.height = 'auto';
    }
  });
  container.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.shiftKey) return;
    const input = e.target.closest('.sq-answer-input');
    if (!input) return;
    e.preventDefault();
    const btn = input.parentElement ? input.parentElement.querySelector('.sq-answer-send') : null;
    if (btn) btn.click();
  });
}

// ─── Dialog: open/close, tabs ─────────────────────────────────
// focusInput: only the "?" button focuses the input (otherwise on
// mobile devices the keyboard pops up on a highlight click)
// Bell: auto-read answers to script questions while the dialog is open
// (viewing = seen; keeps the bell free of LLM answers
// that were already visible in the dialog)
function sqAutoReadAnswerNotifs() {
  fetch('/api/notifications/read-type', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'script_question_answer', course_id: courseId }),
  }).catch(() => {});
}

function sqOpenDialog(focusInput = false) {
  snDialog.classList.add('hidden'); // only one dialog open at a time
  sqDialog.classList.remove('hidden');
  // Reload on every open: answers may have arrived during the
  // closed phase (as with the DM panel, otherwise the last
  // rendered state shows until the next poll).
  sqLoaded = true;
  const loaded = sqLoad();
  sqMarkSeen();
  sqAutoReadAnswerNotifs();
  sqShowPending();
  if (focusInput) setTimeout(() => document.getElementById('sq-input').focus(), 50);
  return loaded;
}

// Close dialog (✕, button, click beside) = discard selection →
// provisional highlight gone, does not show up again on reopening
function sqCloseDialog(dlg) {
  if (dlg === sqDialog && !dlg.classList.contains('hidden')) sqMarkSeen(); // what was open is read
  dlg.classList.add('hidden');
  sqSelection = null;
  sqUpdateQuoteChip();
  sqApplyMarks();
}

// Click beside closes the open dialog — except when selecting
// text (selection not empty) or clicking buttons/highlights that
// themselves open a dialog. composedPath: the target may already have been
// removed from the DOM during the click (re-render in the dialog).
document.addEventListener('click', (e) => {
  // Programmatic clicks (e.g. expanding a chapter when jumping from the dialog) never close
  if (!e.isTrusted) return;
  const dlg = !sqDialog.classList.contains('hidden') ? sqDialog
    : !snDialog.classList.contains('hidden') ? snDialog : null;
  if (!dlg) return;
  const path = e.composedPath();
  if (path.some((el) => el === sqDialog || el === snDialog || (el.matches && el.matches(
    '#script-question-fab, #script-note-fab, #script-mark-fab, mark.sq-mark, mark.sn-mark, .sn-icon'
    + (QA_CFG.keepOpenSelector ? ', ' + QA_CFG.keepOpenSelector : ''))))) return;
  const sel = window.getSelection();
  if (sel && !sel.isCollapsed) return;
  sqCloseDialog(dlg);
});

// "?" button toggles the dialog (second click hides it again)
document.getElementById('script-question-fab').addEventListener('click', () => {
  if (sqDialog.classList.contains('hidden')) sqOpenDialog(true);
  else sqCloseDialog(sqDialog);
});
document.getElementById('sq-close').addEventListener('click', () => sqCloseDialog(sqDialog));

function sqSwitchTab(which) {
  const mine = which === 'mine';
  sqActiveTab = which; // highlight mode depends on the active tab
  localStorage.setItem(sqKey('tab'), which);
  const tabMine = document.getElementById('sq-tab-mine');
  const tabAll = document.getElementById('sq-tab-all');
  const activeCls = 'flex-1 py-2 text-sm font-semibold transition text-blue-600 border-b-2 border-blue-600';
  const idleCls = 'flex-1 py-2 text-sm font-semibold transition text-gray-400 border-b-2 border-transparent hover:text-gray-600';
  tabMine.className = mine ? activeCls : idleCls;
  tabAll.className = !mine ? activeCls : idleCls;
  document.getElementById('sq-body-mine').classList.toggle('hidden', !mine);
  document.getElementById('sq-body-all').classList.toggle('hidden', mine);
  sqApplyMarks(); // mode changes with the tab → update highlights
}
document.getElementById('sq-tab-mine').addEventListener('click', () => sqSwitchTab('mine'));
document.getElementById('sq-tab-all').addEventListener('click', () => sqSwitchTab('all'));

// Status filter for both question lists (open / addressed / all)
const sqFilterSelect = document.getElementById('sq-status-filter');
sqFilterSelect.addEventListener('change', async () => {
  sqFilter = sqFilterSelect.value;
  const mineBody = document.getElementById('sq-body-mine');
  const allBody = document.getElementById('sq-body-all');
  if (!sqTabHasDirtyInput(mineBody)) await sqRenderTab('mine');
  if (!sqTabHasDirtyInput(allBody)) await sqRenderTab('all');
  sqApplyMarks(); // status filter also applies to the highlights in the script
});

// ─── Highlights: toggle on/off (persisted per course) ─────────
// Whether only own or all questions are highlighted depends on the active
// tab ("My questions" = 'mine' / "All questions" = 'all').
function sqMarkKey() { return sqKey('mark'); }
function sqMarksOn() {
  const v = localStorage.getItem(sqMarkKey());
  // Default: on. Legacy: 'none' => off, 'mine'/'all' => on.
  return v !== 'off' && v !== 'none';
}
function sqMarkMode() {
  if (!sqMarksOn()) return 'none';
  return sqActiveTab === 'all' ? 'all' : 'mine';
}
const sqMarkToggle = document.getElementById('sq-mark-toggle');
sqMarkToggle.addEventListener('change', () => {
  localStorage.setItem(sqMarkKey(), sqMarkToggle.checked ? 'on' : 'off');
  sqApplyMarks();
});

// ─── Composer: anonymous chip (persisted per course) ──────────
// Anyone who asks anonymously once will probably want to next time too.
const sqAnonChip = document.getElementById('sq-anon-chip');
function sqAnonOn() { return localStorage.getItem(sqKey('anon')) === 'on'; }
function sqAnonChipStyle() {
  const on = sqAnonOn();
  sqAnonChip.classList.toggle('border-purple-300', on);
  sqAnonChip.classList.toggle('bg-purple-100', on);
  sqAnonChip.classList.toggle('text-purple-700', on);
  sqAnonChip.classList.toggle('border-gray-300', !on);
  sqAnonChip.classList.toggle('bg-white', !on);
  sqAnonChip.classList.toggle('text-gray-500', !on);
}
sqAnonChip.addEventListener('click', () => {
  localStorage.setItem(sqKey('anon'), sqAnonOn() ? 'off' : 'on');
  sqAnonChipStyle();
});

// ─── Composer: selection reference (quote) ────────────────────
// The selection applies to both composers (questions "sq" + notes "sn")
function sqUpdateQuoteChip() {
  sqUpdateMarkFab();
  const has = sqSelection && sqSelection.quote;
  for (const k of ['sq', 'sn']) {
    document.getElementById(k + '-quote-chip').classList.toggle('hidden', !has);
    if (has) {
      document.getElementById(k + '-quote-text').textContent = '„' + sqSelection.quote + '“';
      document.getElementById(k + '-quote-section').textContent = sqSelection.label ? '— ' + sqSelection.label : '';
    }
  }
}
for (const k of ['sq', 'sn']) {
  document.getElementById(k + '-quote-clear').addEventListener('click', () => {
    sqSelection = null;
    sqUpdateQuoteChip();
    sqApplyMarks(); // remove provisional highlight
  });
}

const sqInput = document.getElementById('sq-input');
document.getElementById('sq-send').addEventListener('click', sqSend);
sqInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sqSend(); }
});
sqInput.addEventListener('input', () => {
  // Keep base height 86px (= button column on the right), grow up to 120px
  sqInput.style.height = 'auto';
  sqInput.style.height = Math.min(Math.max(sqInput.scrollHeight, 86), 120) + 'px';
});

// Capture text selection in the script (only new, non-empty selection —
// a click into the dialog would otherwise discard the selection). In addition
// a context around the selection is stored so that the location is still
// found unambiguously when the text occurs multiple times.
document.addEventListener('selectionchange', () => {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
  const range = sel.getRangeAt(0);
  // Ignore selection in form fields (tutor edit mode)
  const anc = range.commonAncestorContainer;
  if (anc.nodeType === Node.ELEMENT_NODE && (anc.tagName === 'TEXTAREA' || anc.tagName === 'INPUT')) return;
  if (QA_CFG.enabled && !QA_CFG.enabled()) return;
  const reading = QA_CFG.readingRoot();
  if (!reading || !reading.contains(range.commonAncestorContainer)) return;
  // Page provides content root (text map), key, API fields, label
  const target = QA_CFG.selectionTarget(range);
  if (!target) return;
  const md = target.root;

  let quote = '';
  let quoteCtx = null;
  let quoteOff = 0;
  let quotePos = 0; // position in the chapter text (sorting of the notes)
  if (md) {
    // Extract consistently with the later DOM search (incl. offsets)
    const info = sqSelectionInfo(md, range);
    if (info) {
      // Trim in normalized space (norm = whitespace collapsed to ' ')
      let s = info.inv[info.start];
      let e = info.inv[info.end - 1] + 1;
      while (s < e && info.norm[s] === ' ') s++;
      while (e > s && info.norm[e - 1] === ' ') e--;
      if (e > s) {
        quote = info.norm.slice(s, e).slice(0, 1000);
        quotePos = s;
        const cStart = Math.max(0, s - 120);
        const cEnd = Math.min(info.norm.length, e + 120);
        // Very long selection: omit context (quote is then unambiguous)
        if (cEnd - cStart <= 1990) {
          quoteCtx = info.norm.slice(cStart, cEnd);
          quoteOff = s - cStart;
        }
      }
    }
  }
  // Fallback without context (e.g. selection outside loaded content)
  if (!quote) quote = (sel.toString() || '').replace(/\s+/g, ' ').trim();
  if (!quote) return;
  sqSelection = {
    quote,
    quoteCtx,
    quoteOff,
    quotePos,
    key: target.key || null,   // content root of the selection (for the provisional highlight)
    ctx: target.ctx || {},     // API fields (section_id or deck_id/slide_*)
    label: target.label || null,
  };
  sqUpdateQuoteChip();
  // Dialog already open: color the new selection directly after a short pause
  // (not while the mouse is still pressed)
  clearTimeout(sqPendingTimer);
  if (sqPendingKind()) sqPendingTimer = setTimeout(sqShowPendingWhenIdle, 500);
});

// ─── Provisional highlight of the current selection ───────────
// As long as a dialog is open, the chosen location (sqSelection)
// is already colored in its color (blue = question, yellow = note).
// Part of sqApplyMarksToRoot → survives re-renders/polling.
let sqPendingTimer = null;
let sqPointerDown = false;
document.addEventListener('pointerdown', () => { sqPointerDown = true; });
document.addEventListener('pointerup', () => {
  sqPointerDown = false;
  if (sqPendingTimer) { clearTimeout(sqPendingTimer); sqPendingTimer = setTimeout(sqShowPendingWhenIdle, 300); }
});
function sqShowPendingWhenIdle() {
  sqPendingTimer = null;
  if (!sqPointerDown && sqPendingKind()) sqShowPending();
}
function sqPendingKind() {
  if (!sqDialog.classList.contains('hidden')) return 'sq';
  if (!snDialog.classList.contains('hidden')) return 'sn';
  return null;
}
function sqShowPending() {
  if (!sqSelection || !sqSelection.quote || !sqSelection.key) return;
  // Clear browser selection: the DOM is rebuilt, the color replaces it
  const sel = window.getSelection();
  if (sel) sel.removeAllRanges();
  sqApplyMarks();
}

// ─── Highlights of the questions in the script ────────────────
function sqNormalize(text) {
  return (text || '').replace(/\s+/g, ' ').trim();
}

// Invisible helper text (KaTeX MathML, Mermaid SVG): ignored identically
// in the quote extraction AND in the DOM search → both
// sides use exactly the same text basis (independent of how
// the browser computes sel.toString()).
const SQ_AUX_SELECTOR = '.katex-mathml, svg, aside.notes, .sn-icon'; // aside.notes = speaker notes (slides, lecturers only); .sn-icon = 📝 icons
function sqAuxTextFilter(node) {
  if (node.nodeType !== Node.TEXT_NODE) return NodeFilter.FILTER_SKIP;
  const p = node.parentElement;
  if (p && p.closest(SQ_AUX_SELECTOR)) return NodeFilter.FILTER_REJECT;
  return NodeFilter.FILTER_ACCEPT;
}

// Text map of the section (visible text only): all text nodes in
// document order + full text + normalized full text with
// offset map (normalized index → original index).
function sqBuildTextMap(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, sqAuxTextFilter);
  const nodes = [];
  let full = '';
  let n = walker.nextNode();
  while (n) { nodes.push(n); full += n.nodeValue; n = walker.nextNode(); }
  let norm = '';
  const pos = [];
  for (let i = 0; i < full.length; i++) {
    const ch = full[i];
    if (/\s/.test(ch)) {
      if (norm.length > 0 && /\s/.test(norm[norm.length - 1])) continue;
      norm += ' ';
      pos.push(i);
    } else {
      norm += ch;
      pos.push(i);
    }
  }
  return { nodes, full, norm, pos };
}

// Whitespace + invisible characters (ZWSP, invisible function, …):
// ignored in the fallback match because older quotes (captured via
// browser sel.toString()) can contain different spaces than the current DOM text,
// e.g. with formulas.
const SQ_NS_RE = /[\s\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff]/;
const SQ_NS_RE_G = new RegExp(SQ_NS_RE.source, 'g');

// Convert range in full-text coordinates (start/end in the sqBuildTextMap full text)
// into start/end node + offset.
function sqRangeFromFull(nodes, fullStart, fullEnd) {
  let offset = 0;
  let start = null;
  let end = null;
  for (const node of nodes) {
    const len = node.nodeValue.length;
    if (!start && offset + len > fullStart) start = { node, offset: fullStart - offset };
    if (offset + len >= fullEnd) {
      end = { node, offset: Math.min(fullEnd - offset, len) };
      break;
    }
    offset += len;
  }
  if (!start || !end) return null;
  return { start, end };
}

// Search the quote in the section text (whitespace-tolerant, best effort).
// innerStart/innerLen: return only a sub-range of the match
// (when the "quote" is a larger context that contains the actual
// selection); without innerLen the whole match is highlighted.
function sqFindQuoteIn(root, quote, innerStart = 0, innerLen = 0) {
  const target = sqNormalize(quote);
  if (!target) return null;
  // Subtract leading spaces removed by trimming (context starts e.g. with
  // " ") from the inner offset — otherwise the highlight shifts
  innerStart -= (quote || '').replace(/\s+/g, ' ').length - (quote || '').replace(/\s+/g, ' ').trimStart().length;
  const { nodes, norm, pos } = sqBuildTextMap(root);

  // Normalize inner range: without innerLen the whole target is the
  // quote (older questions without context).
  const iStart = Math.max(0, Math.min(innerStart, target.length));
  const iLen = innerLen > 0
    ? Math.min(innerLen, target.length - iStart)
    : target.length - iStart;
  // Projection of the inner range onto NS coordinates (for the fallback):
  // nsStart = number of non-NS characters before the range, nsLen = number of
  // non-NS characters in the range.
  let nsStart = 0;
  let nsLen = 0;
  for (let i = 0; i < target.length; i++) {
    if (SQ_NS_RE.test(target[i])) continue;
    if (i < iStart) nsStart++;
    else if (i < iStart + iLen) nsLen++;
  }

  let origStart = null;
  let origEnd = null;
  const idx = norm.indexOf(target);
  if (idx >= 0) {
    // Exact match: 1:1 mapping, inner range directly usable
    const from = idx + iStart;
    const to = from + iLen;
    if (to > from) {
      origStart = pos[from];
      origEnd = pos[to - 1] + 1;
    }
  } else {
    // Fallback: ignore whitespace/invisible characters (repairs
    // older quotes whose spaces differ from the DOM text).
    // The inner range is mapped onto the match via the NS projection
    // – without it the whole context (instead of the quote) would be
    // highlighted.
    const targetNs = target.replace(SQ_NS_RE_G, '');
    if (targetNs.length >= 8) {
      let normNs = '';
      const posNs = [];
      for (let i = 0; i < norm.length; i++) {
        if (SQ_NS_RE.test(norm[i])) continue;
        normNs += norm[i];
        posNs.push(pos[i]);
      }
      const idxNs = normNs.indexOf(targetNs);
      if (idxNs >= 0) {
        const from = idxNs + nsStart;
        const to = from + nsLen;
        if (to > from) {
          origStart = posNs[from];
          origEnd = posNs[to - 1] + 1;
        }
      }
    }
  }
  if (origStart === null || origEnd === null) return null;
  return sqRangeFromFull(nodes, origStart, origEnd);
}

// ── Robust range boundary logic ────────────────────────────────
// compareBoundaryPoints(how, other) is deliberately NOT used:
// the operand order is unreliably documented and caused
// a bug here (overlap test never matched).
// Instead only unambiguous primitives: intersectsNode() +
// compareDocumentPosition().

// Is a range inverted (end before start, e.g. dragged right→left)?
function sqRangeInverted(r) {
  const sc = r.startContainer, so = r.startOffset;
  const ec = r.endContainer, eo = r.endOffset;
  if (sc === ec) return eo < so;
  const rel = ec.compareDocumentPosition(sc);
  if (rel & Node.DOCUMENT_POSITION_FOLLOWING) return true; // sc lies after ec
  if (rel & Node.DOCUMENT_POSITION_CONTAINS) {
    // ec: element that contains sc (deeper). The end (ec, eo) lies between
    // the ec children; the start lies in the subtree of the child c that holds sc.
    // Inverted if the end begins before c (eo <= index of c).
    let c = sc;
    while (c.parentNode !== ec && c.parentNode) c = c.parentNode;
    let k = 0;
    for (let x = ec.firstChild; x !== null && x !== c; x = x.nextSibling) k++;
    return eo <= k;
  }
  if (rel & Node.DOCUMENT_POSITION_CONTAINED_BY) {
    // sc: element that contains ec (deeper). The start (sc, so) lies between
    // the sc children; the end lies in the subtree of the child c that holds ec.
    // Inverted if the start lies after c (so > index of c).
    let c = ec;
    while (c.parentNode !== sc && c.parentNode) c = c.parentNode;
    let k = 0;
    for (let x = sc.firstChild; x !== null && x !== c; x = x.nextSibling) k++;
    return so > k;
  }
  return false; // sc lies before ec
}

// Does node n begin at/after the end of the range? (for walk abort)
function sqNodeAtOrAfterRangeEnd(n, R) {
  const q = R.endContainer;
  if (n === q) return R.endOffset === 0;
  return !!(n.compareDocumentPosition(q) & Node.DOCUMENT_POSITION_PRECEDING);
}

// Extract selection text with the same filter logic as sqFindQuoteIn,
// so that the stored quote can later be found exactly in the DOM.
// Additionally returns the offsets of the selection within the raw
// section full text. An inverted selection (dragged right→left) is
// normalized first — the overlap check only works for start < end.
function sqSelectionInfo(root, range) {
  let sc = range.startContainer;
  let so = range.startOffset;
  let ec = range.endContainer;
  let eo = range.endOffset;
  if (sqRangeInverted(range)) {
    [sc, so, ec, eo] = [ec, eo, sc, so];
  }
  const nr = document.createRange();
  nr.setStart(sc, so);
  nr.setEnd(ec, eo);

  const { nodes, full, norm, pos } = sqBuildTextMap(root);
  // Inverse offset map: raw index → normalized index (further
  // whitespace characters of a run inherit the index of the first)
  const inv = new Array(full.length);
  for (let i = 0; i < pos.length; i++) inv[pos[i]] = i;
  for (let i = 1; i < full.length; i++) if (inv[i] === undefined) inv[i] = inv[i - 1];

  let running = 0;
  let start = null;
  let end = null;
  let text = '';
  for (const n of nodes) {
    const len = n.nodeValue.length;
    if (nr.intersectsNode(n)) {
      let a = 0;
      let b = len;
      if (nr.startContainer === n) a = nr.startOffset;
      if (nr.endContainer === n) b = nr.endOffset;
      if (b > a) {
        if (start === null) start = running + a;
        end = running + b;
        text += n.nodeValue.slice(a, b);
      }
    }
    running += len;
  }
  if (start === null || end === null || !text) return null;
  return { text, start, end, norm, inv };
}

// Atomic structures (KaTeX incl. display formulas): the internal
// spans are positioned and must NOT be touched —
// splitting/moving would destroy the rendering (formula collapses
// into a row of characters). If a mark range touches such an
// element, the whole element is marked (range slightly widened).
const SQ_ATOMIC_SELECTOR = '.katex, .katex-display';
// Inline elements may be wrapped as a whole (even with only
// partial coverage — range is widened to the element).
// Block elements are entered instead (→ possibly several marks).
const SQ_INLINE_TAGS = new Set([
  'A', 'ABBR', 'B', 'BR', 'BUTTON', 'CANVAS', 'CODE', 'DEL', 'EM',
  'EMBED', 'IMG', 'I', 'IFRAME', 'INS', 'KBD', 'LABEL', 'MARK', 'METER',
  'OBJECT', 'Q', 'S', 'SAMP', 'SMALL', 'SPAN', 'STRONG', 'SUB', 'SUP',
  'SVG', 'TIME', 'U', 'VAR', 'VIDEO',
]);

// Containers in which text nodes are only formatting whitespace.
const SQ_STRUCT_TAGS = new Set([
  'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'COLGROUP', 'UL', 'OL', 'DL',
]);

// Wrap inline element as a whole? Only if it lies completely in the range
// or contains no markable text (img, br, svg, …). Partially
// covered elements with text (em, strong, a, …) are entered → only
// the selected part is marked. Own marks are always
// entered (note and question marks nest exactly).
function sqWrapWhole(n, R) {
  if (n.matches('mark.sq-mark, mark.sn-mark')) return false;
  if (!(n.textContent || '').trim() || n.tagName.toUpperCase() === 'SVG') return true;
  const nr = document.createRange();
  nr.selectNode(n);
  return R.compareBoundaryPoints(Range.START_TO_START, nr) <= 0
    && R.compareBoundaryPoints(Range.END_TO_END, nr) >= 0;
}

// Wraps the range [start, end) in <mark class="sq-mark"> (question) or
// <mark class="sn-mark"> (note, kind 'sn').
// Splits the range into pieces: plain text nodes (split at the range
// boundaries — safe, same parent) and whole elements
// (atomic/inline). Block elements are never wrapped as a whole.
function sqWrapRange(root, start, end, qid, kind = 'sq') {
  const R = document.createRange();
  R.setStart(start.node, start.offset);
  R.setEnd(end.node, end.offset);

  // Phase 1: collect decisions in document order (no
  // DOM changes — otherwise the live TreeWalker would see the new nodes)
  const decisions = [];
  const collected = new Set();
  const walker = document.createTreeWalker(
    root,
    NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
    (node) => {
      if (node.nodeType === Node.TEXT_NODE) {
        const p = node.parentElement;
        if (p && p.closest(SQ_AUX_SELECTOR)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
      if (node.closest('.katex-mathml')) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  );
  let n = walker.nextNode();
  while (n) {
    // Already covered by a collected anchor element?
    let covered = false;
    for (let anc = n.parentElement; anc && anc !== root; anc = anc.parentElement) {
      if (collected.has(anc)) { covered = true; break; }
    }
    if (!covered) {
      if (R.intersectsNode(n)) {
        // n overlaps the mark range
        if (n.nodeType === Node.TEXT_NODE) {
          // Never wrap whitespace directly in table/list structure (between
          // <tr>/<td>/<li>) — a <mark> there creates an
          // anonymous table cell (→ "new cells") or broken layout.
          if (SQ_STRUCT_TAGS.has(n.parentNode.nodeName)) { n = walker.nextNode(); continue; }
          const len = n.nodeValue.length;
          const a = R.startContainer === n ? R.startOffset : 0;
          const b = R.endContainer === n ? R.endOffset : len;
          decisions.push({ node: n, a, b });
        } else if (n.matches('.aicampus-eq-num')) {
          // Never mark the equation number along: it must remain a flex sibling
          // of the formula (otherwise it slips below the formula)
          collected.add(n);
        } else if (n.matches(SQ_ATOMIC_SELECTOR) || (SQ_INLINE_TAGS.has(n.tagName.toUpperCase()) && sqWrapWhole(n, R))) {
          decisions.push({ elem: n });
          collected.add(n);
        }
        // otherwise: block element → enter (children are processed separately)
      } else if (sqNodeAtOrAfterRangeEnd(n, R)) {
        break; // n begins at/after the range end → n and all following lie behind the range
      }
    }
    n = walker.nextNode();
  }

  // Phase 2: split text nodes, build pieces list (document order)
  const pieces = [];
  for (const d of decisions) {
    if (d.elem) {
      pieces.push(d.elem);
      continue;
    }
    let mid = d.node;
    if (d.a > 0) mid = mid.splitText(d.a);
    const midLen = mid.nodeValue.length;
    // splitText() returns the REST after the offset — mid keeps the piece
    // [0, d.b - d.a). Therefore do NOT assign (otherwise the rest after
    // the selection would be marked instead of the selection itself).
    if (d.b - d.a < midLen) mid.splitText(d.b - d.a);
    if (mid.nodeValue.length > 0) pieces.push(mid);
  }
  if (!pieces.length) return;

  // Phase 3: per contiguous piece run with the same parent
  // exactly one mark (for ranges across several blocks)
  let i = 0;
  while (i < pieces.length) {
    const parent = pieces[i].parentNode;
    let j = i;
    while (j + 1 < pieces.length && pieces[j + 1].parentNode === parent) j++;
    const mark = document.createElement('mark');
    mark.className = kind + '-mark';
    mark.setAttribute('data-qids', String(qid));
    parent.replaceChild(mark, pieces[i]);
    for (let k = i; k <= j; k++) mark.appendChild(pieces[k]);
    i = j + 1;
  }
}

// Remove previous highlights (unwrap) + normalize text nodes
function sqUnwrapMarks(contentEl) {
  contentEl.querySelectorAll('mark.sq-mark, mark.sn-mark').forEach((m) => {
    const parent = m.parentNode;
    while (m.firstChild) parent.insertBefore(m.firstChild, m);
    parent.removeChild(m);
    parent.normalize();
  });
}

// Find the quoted location of a question in the section.
// With context: found if the context (exact or whitespace-
// tolerant) still occurs in the script. If the context is stale (script
// was changed), the quote is relocated using the stored surroundings
// (sqFindStaleQuote) — the location stays unmarked
// only if the quote is ambiguous and no surrounding is unambiguous enough,
// so that a wrong location is never marked.
// Without context (older questions): bare quote.
function sqFindQuestionQuote(contentEl, q) {
  if (!q.quote) return null;
  if (q.quote_ctx) {
    const found = sqFindQuoteIn(contentEl, q.quote_ctx, q.quote_off || 0, q.quote.length);
    if (found) return found;
    return sqFindStaleQuote(contentEl, q);
  }
  return sqFindQuoteIn(contentEl, q.quote);
}

// Stale context (script was changed since the question was
// created): search the quote itself and determine the most likely
// location via the stored surroundings
// (120 characters before/after the quote in the context). Marked only if the quote is unambiguous
// OR the best surrounding fits clearly better than a random
// match (LCS similarity ≥ SQ_STALE_CTX_MIN_SIMILARITY).
const SQ_STALE_CTX_MIN_SIMILARITY = 0.75;
function sqFindStaleQuote(contentEl, q) {
  const t = sqNormalize(q.quote);
  if (!t) return null;
  const { nodes, norm, pos } = sqBuildTextMap(contentEl);
  const occ = [];
  let idx = 0;
  while ((idx = norm.indexOf(t, idx)) >= 0) {
    occ.push(idx);
    idx += Math.max(1, t.length);
  }
  if (occ.length === 0) return null;
  if (occ.length === 1) {
    return sqRangeFromFull(nodes, pos[occ[0]], pos[occ[0] + t.length - 1] + 1);
  }
  const ctx = (q.quote_ctx || '').replace(/\s+/g, ' '); // do not trim: quote_off counts from the context start
  const off = Math.max(0, Math.min(q.quote_off || 0, Math.max(0, ctx.length - t.length)));
  if (ctx.slice(off, off + t.length) !== t) return null; // inconsistent data
  let best = null;
  let bestScore = 0;
  for (const i of occ) {
    const score = sqCtxWindowSimilarity(ctx, off, t.length, norm, i);
    if (score > bestScore) { bestScore = score; best = i; }
  }
  if (best === null || bestScore < SQ_STALE_CTX_MIN_SIMILARITY) return null;
  return sqRangeFromFull(nodes, pos[best], pos[best + t.length - 1] + 1);
}

// Similarity (LCS share) between the stored surroundings (context of
// 120 characters before/after the quote) and the actual surroundings at
// an occurrence in the section text.
function sqCtxWindowSimilarity(ctx, off, quoteLen, norm, occIdx) {
  const W = 120;
  const bLen = Math.min(W, off, occIdx);
  const aLen = Math.min(W, ctx.length - (off + quoteLen), norm.length - (occIdx + quoteLen));
  const beforeC = ctx.slice(off - bLen, off);
  const afterC = ctx.slice(off + quoteLen, off + quoteLen + aLen);
  const beforeD = norm.slice(occIdx - bLen, occIdx);
  const afterD = norm.slice(occIdx + quoteLen, occIdx + quoteLen + aLen);
  const total = beforeC.length + afterC.length;
  if (total === 0) return 0;
  return (sqLcsLen(beforeC, beforeD) + sqLcsLen(afterC, afterD)) / total;
}

// Length of the longest common subsequence (DP; window ≤ 120 characters).
function sqLcsLen(a, b) {
  if (!a.length || !b.length) return 0;
  let prev = new Array(b.length + 1).fill(0);
  for (let i = 1; i <= a.length; i++) {
    const cur = [0];
    for (let j = 1; j <= b.length; j++) {
      cur[j] = a[i - 1] === b[j - 1]
        ? prev[j - 1] + 1
        : Math.max(prev[j], cur[j - 1]);
    }
    prev = cur;
  }
  return prev[b.length];
}

// Re-set highlights (questions blue, notes yellow, provisional selection) in a
// content root. key: key of the root (QA_CFG.itemKey).
function sqApplyMarksToRoot(contentEl, key) {
  if (sqFlashState && sqFlashState.mdEl === contentEl) return; // active flash
  sqUnwrapMarks(contentEl);
  if (QA_CFG.enabled && !QA_CFG.enabled()) { snPlaceIcons(contentEl); return; }
  const mode = sqMarkMode();
  const qaOn = (kind) => !QA_CFG.enabled || QA_CFG.enabled(kind);
  for (const q of (mode === 'none' || !qaOn('sq') ? [] : sqData)) {
    if (!q.quote) continue;
    if (mode === 'mine' && !q.is_mine) continue;
    if (sqFilter !== 'all' && q.status !== sqFilter) continue; // status filter from the dialog also applies to the highlight
    const k = QA_CFG.itemKey(q);
    if (k != null && k !== key) continue; // null = search in every root (legacy questions)
    const found = sqFindQuestionQuote(contentEl, q);
    if (found) sqWrapRange(contentEl, found.start, found.end, q.id);
  }
  // Private notes (yellow) — after the questions, nest if applicable
  if (snMarksOn() && qaOn('sn')) {
    for (const n of snData) {
      if (!n.quote || QA_CFG.itemKey(n) !== key) continue;
      const found = sqFindQuestionQuote(contentEl, n);
      if (found) sqWrapRange(contentEl, found.start, found.end, n.id, 'sn');
    }
  }
  // Provisional highlight of the current selection (dialog open)
  const pk = sqPendingKind();
  if (pk && sqSelection && sqSelection.quote && sqSelection.key === key) {
    const found = sqFindQuestionQuote(contentEl, {
      quote: sqSelection.quote, quote_ctx: sqSelection.quoteCtx, quote_off: sqSelection.quoteOff,
    });
    if (found) sqWrapRange(contentEl, found.start, found.end, 'pending', pk);
  }
  snPlaceIcons(contentEl);
}

function sqApplyMarks() {
  QA_CFG.forEachRoot((el, key) => sqApplyMarksToRoot(el, key));
}

// ─── Navigation between script and questions ─────────────────
function sqFlashEl(el, block = 'start') {
  // 'start' (default): start of the element visible (question list in the dialog);
  // 'center': highlighted location in the center (towards the script)
  el.scrollIntoView({ behavior: 'smooth', block });
  el.style.outline = '2px solid #60a5fa';
  el.style.outlineOffset = '2px';
  setTimeout(() => { el.style.outline = ''; el.style.outlineOffset = ''; }, 2000);
}

function sqFindMark(qid, scope = document, kind = 'sq') {
  const s = String(qid);
  for (const m of scope.querySelectorAll(`mark.${kind}-mark`)) {
    if ((m.getAttribute('data-qids') || '').split(',').includes(s)) return m;
  }
  return null;
}

// Active temporary flash (sqTemporaryFlash), if one is running
let sqFlashState = null;

// Highlight exactly this location briefly (independent of the highlight
// mode, e.g. with "highlight none"), flash it and then restore
// the usual highlight state.
// show(mark): make the highlight visible (default: scroll there + flash)
function sqTemporaryFlash(mdEl, key, q, onNotFound, kind = 'sq', show = (m) => sqFlashEl(m, 'center')) {
  if (sqFlashState) {
    clearTimeout(sqFlashState.timer);
    const old = sqFlashState;
    sqFlashState = null;
    sqApplyMarksToRoot(old.mdEl, old.key);
  }
  sqUnwrapMarks(mdEl);
  const found = sqFindQuestionQuote(mdEl, q);
  if (!found) { onNotFound(); return; }
  sqWrapRange(mdEl, found.start, found.end, q.id, kind);
  const m = sqFindMark(q.id, mdEl, kind);
  if (!m) { onNotFound(); return; }
  show(m);
  const timer = setTimeout(() => {
    if (sqFlashState && sqFlashState.timer === timer) {
      sqFlashState = null;
      sqApplyMarksToRoot(mdEl, key);
    }
  }, 2000);
  sqFlashState = { mdEl, key, timer };
}

// Click on question/note in the dialog → to the location in the content (page hook)
function sqScrollToQuestion(q, kind = 'sq') { QA_CFG.jumpTo(q, kind); }

// Click on highlight → open question dialog + highlight thread
// (innermost highlight counts; note highlight/icon → notes dialog)
async function sqOnContentClick(e) {
  const mark = e.target.closest('mark.sq-mark, mark.sn-mark, .sn-icon');
  if (!mark) return;
  if (!mark.classList.contains('sq-mark')) {
    const nid = parseInt((mark.getAttribute('data-qids') || '').split(',')[0]);
    snOpenDialog().then(() => snHighlight(nid));
    return;
  }
  const first = (mark.getAttribute('data-qids') || '').split(',')[0];
  if (!first) return;
  // Wait for the reload, otherwise its re-render interrupts the scrolling
  await sqOpenDialog();
  const qid = parseInt(first);
  const q = sqData.find((x) => x.id === qid);
  if (!q) return;
  // Switch only if the question is not visible in the active tab
  // (in the "All questions" tab all questions are visible → stay there)
  if (sqActiveTab === 'mine' && !q.is_mine) sqSwitchTab('all');
  // Search only in the active tab: the own question is in both lists,
  // sqDialog.querySelector would otherwise possibly find the (hidden) one in the other tab
  const list = sqActiveTab === 'mine' ? document.getElementById('sq-body-mine') : document.getElementById('sq-body-all');
  const el = list.querySelector(`.sq-thread[data-sq-id="${qid}"]`);
  if (el) requestAnimationFrame(() => sqFlashEl(el)); // after layout of the just-shown tab
}

// ─── Private notes / highlights (only for oneself) ─────────────
// Location in the text as with the questions (quote/quote_ctx/quote_off).
// Empty text = pure highlight; without selection = note without highlight.
function snMarksOn() { return localStorage.getItem(sqKey('notemark')) !== 'off'; }
const snMarkToggle = document.getElementById('sn-mark-toggle');
snMarkToggle.addEventListener('change', () => {
  localStorage.setItem(sqKey('notemark'), snMarkToggle.checked ? 'on' : 'off');
  sqApplyMarks();
});
const snSort = document.getElementById('sn-sort');
snSort.addEventListener('change', () => {
  localStorage.setItem(sqKey('notesort'), snSort.value);
  snRender();
});

// 📝 icons at the right edge of the chapter at the height of the respective first
// Highlight of a note with text (reading view only, not edit preview).
// A ResizeObserver keeps it current on layout changes (images, resize).
const snIconObserver = new ResizeObserver((entries) => {
  for (const e of entries) snPositionIcons(e.target);
});
// 📝 icons: per note with text a small icon at the right edge of the
// container (QA_CFG.iconContainer(root, mark): script = chapter body,
// slides = the slide) at the height of the first highlight. The icons may lie
// inside the content root → excluded from the text map via SQ_AUX_SELECTOR.
// Positions in container coordinates (scaling, e.g. by
// Reveal, is factored out).
function snPlaceIcons(contentEl) {
  (contentEl._snIcons || []).forEach((i) => i.remove());
  contentEl._snIcons = [];
  if (!QA_CFG.iconContainer) return;
  const seen = new Set();
  for (const m of contentEl.querySelectorAll('mark.sn-mark')) {
    const id = m.getAttribute('data-qids');
    if (seen.has(id)) continue;
    seen.add(id);
    const n = snData.find((x) => String(x.id) === id);
    if (!n || !n.content) continue;
    const box = QA_CFG.iconContainer(contentEl, m);
    if (!box) continue;
    const icon = document.createElement('div');
    icon.className = 'sn-icon';
    icon.setAttribute('data-qids', id);
    icon.title = _('Open note');
    icon.textContent = '📝';
    icon._mark = m;
    box.appendChild(icon);
    contentEl._snIcons.push(icon);
  }
  snPositionIcons(contentEl);
  if (!contentEl._snObserved) { snIconObserver.observe(contentEl); contentEl._snObserved = true; }
}
function snPositionIcons(contentEl) {
  const byBox = new Map();
  for (const icon of contentEl._snIcons || []) {
    if (!byBox.has(icon.parentElement)) byBox.set(icon.parentElement, []);
    byBox.get(icon.parentElement).push(icon);
  }
  for (const [box, icons] of byBox) {
    if (!box || !box.offsetHeight) continue; // invisible (e.g. other slide) → later
    const b = box.getBoundingClientRect();
    const scale = b.height / box.offsetHeight || 1;
    let lastTop = -1e9;
    let shift = 0;
    for (const icon of icons) {
      const r = icon._mark.getBoundingClientRect();
      const h = r.height / scale;
      const top = Math.round((r.top - b.top) / scale + Math.max(0, (Math.min(h, 24) - 20) / 2));
      // Several notes at the same height → shift to the left
      shift = Math.abs(top - lastTop) < 18 ? shift + 1 : 0;
      lastTop = top;
      icon.style.top = top + 'px';
      icon.style.right = (2 + shift * 22) + 'px';
    }
  }
}

async function snLoad() {
  try {
    const res = await fetch(`/api/courses/${courseId}/script-notes${QA_CFG.listQuery || ''}`, { credentials: 'same-origin' });
    if (!res.ok) return;
    snData = await res.json();
  } catch {
    return;
  }
  await snRender();
  sqApplyMarks();
}

// Sorting: by position in the text (chapter order, then position;
// notes without chapter first) or newest first
function snSorted() {
  const items = snData.slice();
  if (snSort.value === 'new') return items.sort((a, b) => b.created_at.localeCompare(a.created_at));
  // The page provides the sort key (number array), then creation time
  const keys = new Map(items.map((n) => [n, QA_CFG.sortKey(n)]));
  const cmp = (a, b) => {
    const ka = keys.get(a), kb = keys.get(b);
    for (let i = 0; i < Math.max(ka.length, kb.length); i++) {
      const d = (ka[i] || 0) - (kb[i] || 0);
      if (d) return d;
    }
    return a.created_at.localeCompare(b.created_at);
  };
  return items.sort(cmp);
}

async function snRender() {
  const list = document.getElementById('sn-body');
  if (list.querySelector('.sn-edit-input')) return; // do not discard ongoing editing
  const scrollTop = list.scrollTop;
  list.innerHTML = '';
  if (!snData.length) {
    list.innerHTML = `<p class="text-center text-sm text-gray-400 py-6">${_('No notes yet.')}<br>${_('Select text {where} and write a note below — or leave it empty for a plain highlight.', { where: QA_CFG.inContent })}<br>${_('Notes are only visible to you.')}</p>`;
    return;
  }
  for (const n of snSorted()) list.appendChild(await snItemEl(n));
  list.scrollTop = scrollTop;
}

async function snItemEl(n) {
  const el = document.createElement('div');
  el.className = 'sn-item group bg-white rounded-xl border border-yellow-200 p-3';
  el.dataset.snId = String(n.id);
  const jumpable = QA_CFG.canJump(n);
  const jumpAttr = jumpable ? ' cursor-pointer" title="' + _('Jump to location') : '';
  el.innerHTML = `
    <div class="flex items-center gap-2">
      <span class="px-1.5 py-0.5 rounded bg-gray-100 text-[10px] font-semibold text-gray-500 min-w-0 truncate">${sqEscapeHtml(QA_CFG.itemLabel(n) || _('General'))}</span>
      <span class="text-[11px] text-gray-400 ml-auto shrink-0">${sqTimeLabel(n.created_at)}</span>
      <button type="button" class="sn-edit opacity-0 group-hover:opacity-100 text-gray-400 hover:text-gray-700 transition text-sm leading-none shrink-0" title="${_('Edit note')}">✏️</button>
      <button type="button" class="sn-delete opacity-0 group-hover:opacity-100 text-gray-400 hover:text-red-500 transition text-sm leading-none shrink-0" title="${_('Delete note')}">${(window.AICAMPUS_ICONS || {}).trash || "🗑"}</button>
    </div>
    ${n.quote ? `<div class="sn-jump mt-2 bg-yellow-50 border-l-4 border-yellow-300 rounded-r-lg px-2.5 py-1.5 text-xs text-gray-600 break-words hover:bg-yellow-100 transition${jumpAttr}">📖 „${sqEscapeHtml(n.quote)}“</div>` : ''}
    <div class="sn-content markdown-preview mt-1.5 text-sm text-gray-800 break-words${n.content && jumpable ? ' sn-jump' + jumpAttr : ''}"></div>
  `;
  const c = el.querySelector('.sn-content');
  if (n.content) {
    await renderMarkdown(n.content, c, { breaks: true }).catch(() => { c.textContent = n.content; });
  } else {
    c.classList.add('hidden'); // pure highlight: show only the quote
  }
  return el;
}

// Show note in the dialog + briefly highlight
function snHighlight(id) {
  setTimeout(() => {
    const el = document.querySelector(`#sn-body .sn-item[data-sn-id="${id}"]`);
    if (el) sqFlashEl(el);
  }, 80);
}

function snOpenDialog(focusInput = false) {
  if (!sqDialog.classList.contains('hidden')) sqMarkSeen();
  sqDialog.classList.add('hidden'); // only one dialog open at a time
  snDialog.classList.remove('hidden');
  sqShowPending();
  if (focusInput) setTimeout(() => document.getElementById('sn-input').focus(), 50);
  return snRender();
}
document.getElementById('script-note-fab').addEventListener('click', () => {
  if (snDialog.classList.contains('hidden')) snOpenDialog(true);
  else sqCloseDialog(snDialog);
});
document.getElementById('sn-close').addEventListener('click', () => sqCloseDialog(snDialog));

async function snApi(url, method, body) {
  try {
    const res = await fetch(url, {
      method,
      credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) { showToast(data.detail || _('Action failed.'), 'error'); return null; }
    return data;
  } catch (err) {
    showToast(_('Error: {message}', { message: err.message }), 'error');
    return null;
  }
}

// New note / highlight
const snInput = document.getElementById('sn-input');
// Create note/highlight for the current selection (sqSelection)
async function snCreate(content) {
  const sel = sqSelection && sqSelection.quote ? sqSelection : null;
  const created = await snApi(`/api/courses/${courseId}/script-notes`, 'POST', {
    ...sqSelPayload(),
    content,
    pos: sel && sel.quotePos ? sel.quotePos : 0,
  });
  if (!created) return null;
  sqSelection = null;
  sqUpdateQuoteChip();
  window.getSelection().removeAllRanges();
  await snLoad();
  return created;
}

async function snSend() {
  const content = snInput.value.trim();
  if (!content && !(sqSelection && sqSelection.quote)) {
    showToast(_('Select text {where} or write a note.', { where: QA_CFG.inContent }), 'error');
    return;
  }
  const created = await snCreate(content);
  if (!created) return;
  snInput.value = '';
  snInput.style.height = '40px';
  snHighlight(created.id);
}

// Highlight button: only visible with a text selection in the script (or with an open
// dialog with a provisionally colored selection); sets a highlight directly
function sqUpdateMarkFab() {
  const fab = document.getElementById('script-mark-fab');
  const sel = window.getSelection();
  const reading = QA_CFG.readingRoot();
  const live = !!(QA_CFG.enabled ? QA_CFG.enabled('sn') : true) && !!(sel && !sel.isCollapsed && sel.rangeCount && reading
    && reading.contains(sel.getRangeAt(0).commonAncestorContainer));
  const pending = !!(sqPendingKind() && sqSelection && sqSelection.quote && sqSelection.key);
  fab.classList.toggle('sn-fab-off', !(live || pending));
}
document.addEventListener('selectionchange', sqUpdateMarkFab);
document.getElementById('script-mark-fab').addEventListener('click', async () => {
  if (!sqSelection || !sqSelection.quote || !sqSelection.key) {
    showToast(_('Please select text first.'), 'error');
    return;
  }
  // Turn highlights on if applicable, otherwise the new one would be invisible
  if (!snMarksOn()) { localStorage.setItem(sqKey('notemark'), 'on'); snMarkToggle.checked = true; }
  const created = await snCreate('');
  if (created && !snDialog.classList.contains('hidden')) snHighlight(created.id);
});
document.getElementById('sn-send').addEventListener('click', snSend);
snInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); snSend(); }
});
snInput.addEventListener('input', () => {
  snInput.style.height = 'auto';
  snInput.style.height = Math.min(Math.max(snInput.scrollHeight + 2, 40), 160) + 'px';
});

// List: jump, edit, delete (event delegation)
const snBody = document.getElementById('sn-body');
snBody.addEventListener('click', async (e) => {
  const item = e.target.closest('.sn-item');
  if (!item) return;
  const n = snData.find((x) => String(x.id) === item.dataset.snId);
  if (!n) return;
  if (e.target.closest('.sn-delete')) {
    if (!confirm(_('Really delete this note?'))) return;
    if (await snApi('/api/script-notes/' + n.id, 'DELETE')) await snLoad();
    return;
  }
  if (e.target.closest('.sn-edit')) {
    if (item.querySelector('.sn-edit-input')) return;
    const c = item.querySelector('.sn-content');
    c.classList.remove('sn-jump', 'markdown-preview', 'cursor-pointer', 'hidden');
    c.removeAttribute('title');
    c.innerHTML = `
      <textarea rows="3" maxlength="8000" class="sn-edit-input w-full border border-gray-300 rounded-lg px-3 py-2 text-sm resize-y focus:outline-none focus:ring-2 focus:ring-yellow-400" placeholder="${_('Private note… (Markdown & LaTeX)')}"></textarea>
      <div class="mt-1.5 flex justify-end gap-2">
        <button type="button" class="sn-edit-cancel text-xs px-2.5 py-1 rounded-lg border border-gray-300 text-gray-600 hover:bg-gray-50">${_('Cancel')}</button>
        <button type="button" class="sn-edit-save text-xs px-2.5 py-1 rounded-lg bg-yellow-400 hover:bg-yellow-500 text-yellow-900 font-semibold">${_('Save')}</button>
      </div>`;
    const ta = c.querySelector('textarea');
    ta.value = n.content || '';
    ta.focus();
    return;
  }
  if (e.target.closest('.sn-edit-cancel')) {
    item.replaceWith(await snItemEl(n));
    return;
  }
  if (e.target.closest('.sn-edit-save')) {
    const ta = item.querySelector('.sn-edit-input');
    const content = ta.value.trim();
    if (!content && !n.quote) { showToast(_('A note without a highlight must not be empty — delete it if necessary.'), 'error'); return; }
    if (await snApi('/api/script-notes/' + n.id, 'PATCH', { content })) {
      ta.remove(); // editing finished → re-render allowed
      await snLoad();
    }
    return;
  }
  if (e.target.closest('.sn-jump')) sqScrollToQuestion(n, 'sn');
});
snBody.addEventListener('keydown', (e) => {
  const ta = e.target.closest('.sn-edit-input');
  if (!ta) return;
  const item = ta.closest('.sn-item');
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); item.querySelector('.sn-edit-save').click(); }
  if (e.key === 'Escape') { e.preventDefault(); item.querySelector('.sn-edit-cancel').click(); }
});

// API fields for new questions/notes: selection (quote + context) or
// without a selection the page default (slides: current slide)
function sqSelPayload() {
  const s = sqSelection && sqSelection.quote ? sqSelection : null;
  return {
    ...(s ? s.ctx : (QA_CFG.defaultCtx ? QA_CFG.defaultCtx() : {})),
    quote: s ? s.quote : '',
    quote_ctx: s && s.quoteCtx ? s.quoteCtx : null,
    quote_off: s && s.quoteOff ? s.quoteOff : 0,
  };
}

// ─── Start (after QA_CFG was defined by the page) ────────────
function qaInit() {
  sqMe = QA_CFG.me;
  sqMarkToggle.checked = sqMarksOn();
  sqAnonChipStyle();
  snMarkToggle.checked = snMarksOn();
  snSort.value = localStorage.getItem(sqKey('notesort')) === 'new' ? 'new' : 'pos';
  // Persist tab choice per course (default: "All questions")
  sqSwitchTab(localStorage.getItem(sqKey('tab')) === 'mine' ? 'mine' : 'all');
  QA_CFG.readingRoot().addEventListener('click', sqOnContentClick);

  // Load questions + notes directly → highlights are visible immediately
  snLoad();
  sqLoaded = true;
  sqLoad();
  sqMarkSeen(true);

  // Live (SSE, content-live.js): questions/answers changed → reload;
  // read in another tab/device → fetch the time again
  if (window.aicampusWatchContent) aicampusWatchContent(courseId, async (data) => {
    if (data.resync || data.entity_type === 'script_question_seen') sqMarkSeen(true);
    if ((data.resync || data.entity_type === 'script_question') && !sqPolling) {
      sqPolling = true;
      try { await sqLoad(); } finally { sqPolling = false; }
    }
  });

  // Polling with visible tab: every 6 s with an open dialog, otherwise every
  // 5 min as a fallback in case the SSE stream hangs (number on the "?" button)
  let sqLastPoll = Date.now();
  setInterval(async () => {
    const open = !sqDialog.classList.contains('hidden');
    if (document.hidden || sqPolling || (!open && Date.now() - sqLastPoll < 300000)) return;
    sqPolling = true;
    sqLastPoll = Date.now();
    try { await sqLoad(); } finally { sqPolling = false; }
    if (open) sqAutoReadAnswerNotifs();
  }, 6000);
}
