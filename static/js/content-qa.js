/*
 * Fragen + private Notizen/Markierungen zu Kursinhalten (Skript, Folien).
 *
 * Gemeinsamer Code für templates/course/script.html und slides_present.html.
 * HTML/CSS (Buttons + Dialoge): templates/partials/content_qa.html.
 * Klassisches Script (globale Funktionen sq…, sn…): die Seiten rufen u. a.
 * sqLoad, sqOpenDialog, sqApplyMarks, sqApplyMarksToRoot, sqScrollToQuestion.
 *
 * Die Seite definiert VOR qaInit() ein globales QA_CFG:
 *   me                         aktueller Nutzer {name, role, avatar}
 *   keyPrefix                  localStorage-Präfix ('aicampus-script' …)
 *   listQuery                  Query für GET-Listen ('' | '?deck_id=5')
 *   inContent / ofContent      Texte („im Skript“ / „zum Skript“)
 *   readingRoot()              Element mit dem Inhalt (Auswahl, Klicks)
 *   selectionTarget(range)     → {root, key, ctx, label} | null
 *                              root = Inhalts-Wurzel für die Text-Karte,
 *                              ctx = API-Felder (section_id | deck_id, slide_*)
 *   defaultCtx()               API-Felder ohne Auswahl (optional)
 *   forEachRoot(fn(el, key))   alle aktuell gerenderten Inhalts-Wurzeln
 *   itemKey(item)              Wurzel-Schlüssel einer Frage/Notiz (null = alle)
 *   canJump(item), itemLabel(item), sortKey(item) → Zahlen-Array
 *   jumpTo(item, kind)         zur Stelle springen (kind 'sq' | 'sn')
 *   iconContainer(root, mark)  Container für das 📝-Rand-Icon einer Markierung (oder null)
 *   enabled(kind)              Ebene an? kind 'sq' | 'sn', ohne = eine von beiden
 *                              (optional; Folien: Taste M / Overview-Buttons)
 *   keepOpenSelector           Klicks hierauf schließen keinen Dialog (optional)
 */

let sqMe = null; // aktueller Nutzer (QA_CFG.me, gesetzt in qaInit)

const SQ_ROLE_STYLES = {
  PROF: 'bg-red-100 text-red-700',
  TUTOR: 'bg-blue-100 text-blue-700',
  STUDENT: 'bg-green-100 text-green-700',
  ADMIN: 'bg-yellow-100 text-yellow-800',
  LLM: 'bg-purple-100 text-purple-700',
};

let sqData = [];        // Fragen (neueste zuerst)
let sqSelection = null; // { quote, quoteCtx, quoteOff, quotePos, key, ctx, label }
let sqLoaded = false;
let sqPolling = false;
let sqActiveTab = 'mine'; // Aktiver Tab ('mine' | 'all') – steuert den Markierungs-Modus
let sqSeenAt = null; // Gelesen-Zeitpunkt (ms) für die rote Zahl am „?“-Button
let sqFilter = 'all'; // Status-Filter der Fragenliste ('all' | 'open' | 'addressed')

const sqDialog = document.getElementById('sq-dialog');
// localStorage-Schlüssel pro Seite (Skript/Folien) und Kurs
function sqKey(name) { return QA_CFG.keyPrefix + '-' + name + '-' + courseId; }
// Private Notizen (eigener Dialog, gelb) — Logik unten bei „Notizen“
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
  // Emoji groß genug, dass es die Scheibe wie ein Foto füllt
  const emojiCls = size === 'w-7 h-7' ? 'text-base' : 'text-lg';
  return `<div class="${size} rounded-full ${isLLM ? 'bg-purple-100' : 'bg-gray-200'} flex items-center justify-center shrink-0 ${emojiCls}">${isLLM ? '🤖' : '👤'}</div>`;
}

// Status-Chip: für Fragesteller/Staff ein Dropdown (offen / behandelt),
// sonst ein reiner Anzeigechip — farbcodiert wie die Rollen-Dropdowns.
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

// ─── Laden + Rendern ──────────────────────────────────────────
async function sqLoad() {
  try {
    const res = await fetch(`/api/courses/${courseId}/script-questions${QA_CFG.listQuery || ''}`, { credentials: "same-origin" });
    if (!res.ok) return;
    sqData = await res.json();
  } catch {
    return; // kein Netz — nächster Poll
  }
  const mineBody = document.getElementById('sq-body-mine');
  const allBody = document.getElementById('sq-body-all');
  if (!sqTabHasDirtyInput(mineBody)) await sqRenderTab('mine');
  if (!sqTabHasDirtyInput(allBody)) await sqRenderTab('all');
  sqApplyMarks();
  sqUpdateBadge();
}

// ─── Ungelesen-Zahl am „?“-Button ─────────────────────────────
// Neu = Fragen anderer (ohne Antworten) seit dem letzten Öffnen des Dialogs
// (Zeitpunkt in der DB → geräteübergreifend). Bei offenem Dialog keine Zahl.
async function sqMarkSeen(init = false) {
  const q = QA_CFG.listQuery || '';
  try {
    const res = await fetch(`/api/courses/${courseId}/script-questions/seen${q}${init ? (q ? '&' : '?') + 'init=true' : ''}`,
      { method: 'POST', credentials: 'same-origin' });
    if (res.ok) sqSeenAt = Date.parse((await res.json()).seen_at);
  } catch { /* kein Netz — Zahl bleibt */ }
  sqUpdateBadge();
}

function sqUpdateBadge() {
  let n = 0;
  if (sqSeenAt !== null && sqDialog.classList.contains('hidden')) {
    const isNew = (x) => !x.is_mine && Date.parse(x.created_at) > sqSeenAt;
    n = sqData.filter(isNew).length;
  }
  // „?“-Button + ggf. Overview-Toggle der Präsentation (auch wenn ausgegraut)
  document.querySelectorAll('.sq-unread-badge').forEach((badge) => {
    badge.textContent = n > 99 ? '99+' : String(n);
    badge.classList.toggle('hidden', n === 0);
    badge.classList.toggle('flex', n > 0);
  });
}

// Tab nur neu rendern, wenn dort kein eingegebener Text verloren ginge
function sqTabHasDirtyInput(tabEl) {
  if (!tabEl) return true;
  return Array.from(tabEl.querySelectorAll('input, textarea')).some((el) => el.value.trim().length > 0);
}

async function sqRenderTab(which) {
  const list = which === 'mine' ? document.getElementById('sq-body-mine') : document.getElementById('sq-body-all');
  const scrollTop = list.scrollTop; // Sonst springt die Liste beim Re-Render (Status ändern, Polling) nach oben
  list.innerHTML = '';
  let items = which === 'mine' ? sqData.filter((q) => q.is_mine) : sqData;
  if (sqFilter !== 'all') items = items.filter((q) => q.status === sqFilter);
  if (!items.length) {
    const hasAny = which === 'mine' ? sqData.some((q) => q.is_mine) : sqData.length > 0;
    list.innerHTML = hasAny && sqFilter !== 'all'
      ? '<p class="text-center text-sm text-gray-400 py-6">' + _('No questions with this status.') + '</p>'
      : which === 'mine'
        ? `<p class="text-center text-sm text-gray-400 py-6">${_("You haven't asked any questions yet.")}<br>${_('Select text {where} and write the question below — or simply ask directly.', { where: QA_CFG.inContent })}</p>`
        : `<p class="text-center text-sm text-gray-400 py-6">${_('No questions {about} yet.', { about: QA_CFG.ofContent })}</p>`;
    return;
  }
  for (const q of items) list.appendChild(await sqThreadEl(q));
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
  // Anonyme Frage: für alle (auch die/der Autor:in — deren Payload hat
  // noch die echten Daten) 👤-Avatar + „anonym". Umschaltbar nur von der/
  // dem Autor:in selbst: Hover über Avatar, Name ODER Rolle blendet ein
  // 🎭-Overlay auf dem Avatar ein, Klick wechselt.
  const isAnon = !!q.student.anonymous;
  const avatarHtml = sqAvatarHtml(isAnon ? { avatar: null, role: 'STUDENT' } : q.student, 'w-8 h-8');
  // Eigene Frage: kein title auf dem Namen (sonst würde der Klarnamen
  // als Tooltip doppelte angezeigt) — der Wrapper-Title „Anonymisieren
  // — Name ausblenden" gilt für Avatar, Name und Rolle.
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
  // Frage: Markdown + LaTeX (breaks: Zeilenumbrüche bleiben erhalten);
  // Fallback: Rohtext bei Renderer-Fehler. Klick-Ziel (Springen) bleibt
  // der Container — das Rendering ersetzt nur seinen Inhalt.
  const qTextEl = el.querySelector('.sq-question-text');
  await renderMarkdown(q.question || '', qTextEl, { breaks: true }).catch((e) => {
    console.warn('Failed to render question markdown:', e);
    qTextEl.textContent = q.question;
  });
  const respList = el.querySelector('.sq-responses');
  for (const r of q.responses) respList.appendChild(await sqResponseEl(r));
  if (jumpable) {
    // Klick auf Frage oder Zitat → zur markierten Stelle springen
    // (Folien: auch Fragen ohne Zitat → kein Zitat-Block vorhanden)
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

// ─── Neue Frage stellen (optimistischer Temp-Thread) ──────────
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

  // Die KI-Antwort kommt asynchron im Hintergrund und erscheint per Polling.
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

// ─── Antworten + Löschen (Event-Delegation in beiden Tabs) ────
// Antwort-Textarea wächst mit dem Inhalt (max. 120 px) — wie die
// Frage-Eingabe.
function sqAnswerGrow(input) {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
}
for (const container of [document.getElementById('sq-body-mine'), document.getElementById('sq-body-all')]) {
  // Auto-Grow der Antwort-Textareas (Event-Delegation: Threads werden
  // dynamisch neu gebaut)
  container.addEventListener('input', (e) => {
    if (e.target.classList && e.target.classList.contains('sq-answer-input')) sqAnswerGrow(e.target);
  });
  // Status-Dropdown (offen / behandelt) — Chip selbst ist das Select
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
    // Hinweis: Der Server prüft im Hintergrund, ob die KI auf die Nachricht
    // antworten soll (Folgefrage an sie, …) — die Antwort erscheint ggf.
    // kurz darauf per Polling, ohne dass die Eingabe blockiert wird.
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

// ─── Dialog: öffnen/schließen, Tabs ───────────────────────────
// focusInput: nur der "?"-Button fokussiert den Input (sonst springt auf
// mobilen Geräten bei Markierungsklick die Tastatur auf)
// Glocke: Antworten auf Skript-Fragen auto-readen, wenn der Dialog offen
// ist (Ansehen = Gesehen; hält die Glocke auch von LLM-Antworten frei,
// die im Dialog schon sichtbar waren)
function sqAutoReadAnswerNotifs() {
  fetch('/api/notifications/read-type', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ type: 'script_question_answer', course_id: courseId }),
  }).catch(() => {});
}

function sqOpenDialog(focusInput = false) {
  snDialog.classList.add('hidden'); // immer nur ein Dialog offen
  sqDialog.classList.remove('hidden');
  // Bei jedem Öffnen frisch laden: Antworten können in der Schließphase
  // reingekommen sein (wie beim DM-Panel, sonst zeigt das zuletzt
  // gerenderte Bild bis zum nächsten Poll).
  sqLoaded = true;
  sqLoad();
  sqMarkSeen();
  sqAutoReadAnswerNotifs();
  sqShowPending();
  if (focusInput) setTimeout(() => document.getElementById('sq-input').focus(), 50);
}

// Dialog schließen (✕, Button, Klick daneben) = Auswahl verwerfen →
// vorläufige Markierung weg, taucht beim Wiederöffnen nicht mehr auf
function sqCloseDialog(dlg) {
  if (dlg === sqDialog && !dlg.classList.contains('hidden')) sqMarkSeen(); // was offen lag, ist gelesen
  dlg.classList.add('hidden');
  sqSelection = null;
  sqUpdateQuoteChip();
  sqApplyMarks();
}

// Klick daneben schließt den offenen Dialog — außer beim Markieren von
// Text (Auswahl nicht leer) oder Klick auf Buttons/Markierungen, die
// selbst einen Dialog öffnen. composedPath: Ziel kann während des Klicks
// schon aus dem DOM entfernt worden sein (Re-Render im Dialog).
document.addEventListener('click', (e) => {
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

// "?"-Button togglet den Dialog (zweiter Klick blendet ihn wieder aus)
document.getElementById('script-question-fab').addEventListener('click', () => {
  if (sqDialog.classList.contains('hidden')) sqOpenDialog(true);
  else sqCloseDialog(sqDialog);
});
document.getElementById('sq-close').addEventListener('click', () => sqCloseDialog(sqDialog));

function sqSwitchTab(which) {
  const mine = which === 'mine';
  sqActiveTab = which; // Markierungs-Modus hängt vom aktiven Tab ab
  localStorage.setItem(sqKey('tab'), which);
  const tabMine = document.getElementById('sq-tab-mine');
  const tabAll = document.getElementById('sq-tab-all');
  const activeCls = 'flex-1 py-2 text-sm font-semibold transition text-blue-600 border-b-2 border-blue-600';
  const idleCls = 'flex-1 py-2 text-sm font-semibold transition text-gray-400 border-b-2 border-transparent hover:text-gray-600';
  tabMine.className = mine ? activeCls : idleCls;
  tabAll.className = !mine ? activeCls : idleCls;
  document.getElementById('sq-body-mine').classList.toggle('hidden', !mine);
  document.getElementById('sq-body-all').classList.toggle('hidden', mine);
  sqApplyMarks(); // Modus wechselt mit dem Tab → Markierungen aktualisieren
}
document.getElementById('sq-tab-mine').addEventListener('click', () => sqSwitchTab('mine'));
document.getElementById('sq-tab-all').addEventListener('click', () => sqSwitchTab('all'));

// Status-Filter für beide Fragenlisten (offen / behandelt / alle)
const sqFilterSelect = document.getElementById('sq-status-filter');
sqFilterSelect.addEventListener('change', async () => {
  sqFilter = sqFilterSelect.value;
  const mineBody = document.getElementById('sq-body-mine');
  const allBody = document.getElementById('sq-body-all');
  if (!sqTabHasDirtyInput(mineBody)) await sqRenderTab('mine');
  if (!sqTabHasDirtyInput(allBody)) await sqRenderTab('all');
  sqApplyMarks(); // Status-Filter wirkt auch auf die Markierungen im Skript
});

// ─── Markierungen: Toggle an/aus (persistiert pro Kurs) ────────
// Ob nur eigene oder alle Fragen markiert werden, hängt vom aktiven
// Tab ("Meine Fragen" = 'mine' / "Alle Fragen" = 'all') ab.
function sqMarkKey() { return sqKey('mark'); }
function sqMarksOn() {
  const v = localStorage.getItem(sqMarkKey());
  // Standard: an. Legacy: 'none' => aus, 'mine'/'all' => on.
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

// ─── Composer: Anonym-Chip (persistiert pro Kurs) ─────────────
// Wer einmal anonym fragt, will es vermutlich beim nächsten Mal auch.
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

// ─── Composer: Auswahl-Bezug (Quote) ──────────────────────────
// Auswahl gilt für beide Composer (Fragen „sq“ + Notizen „sn“)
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
    sqApplyMarks(); // vorläufige Markierung entfernen
  });
}

const sqInput = document.getElementById('sq-input');
document.getElementById('sq-send').addEventListener('click', sqSend);
sqInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sqSend(); }
});
sqInput.addEventListener('input', () => {
  // Basis-Höhe 86px (= Button-Säule rechts) beibehalten, wachsen bis 120px
  sqInput.style.height = 'auto';
  sqInput.style.height = Math.min(Math.max(sqInput.scrollHeight, 86), 120) + 'px';
});

// Text-Auswahl im Skript erfassen (nur neue, nicht-leere Auswahl —
// ein Klick ins Dialog würde die Auswahl sonst wegwerfen). Zusätzlich
// wird ein Kontext um die Auswahl gespeichert, damit die Stelle auch
// dann eindeutig gefunden wird, wenn der Text mehrfach vorkommt.
document.addEventListener('selectionchange', () => {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
  const range = sel.getRangeAt(0);
  // Auswahl in Formularfeldern (Tutor-Edit-Modus) ignorieren
  const anc = range.commonAncestorContainer;
  if (anc.nodeType === Node.ELEMENT_NODE && (anc.tagName === 'TEXTAREA' || anc.tagName === 'INPUT')) return;
  if (QA_CFG.enabled && !QA_CFG.enabled()) return;
  const reading = QA_CFG.readingRoot();
  if (!reading || !reading.contains(range.commonAncestorContainer)) return;
  // Seite liefert Inhalts-Wurzel (Text-Karte), Schlüssel, API-Felder, Label
  const target = QA_CFG.selectionTarget(range);
  if (!target) return;
  const md = target.root;

  let quote = '';
  let quoteCtx = null;
  let quoteOff = 0;
  let quotePos = 0; // Position im Kapiteltext (Sortierung der Notizen)
  if (md) {
    // Konsistent mit der späteren DOM-Suche extrahieren (inkl. Offsets)
    const info = sqSelectionInfo(md, range);
    if (info) {
      // Trimmen im normierten Raum (norm = Whitespace auf ' ' kollabiert)
      let s = info.inv[info.start];
      let e = info.inv[info.end - 1] + 1;
      while (s < e && info.norm[s] === ' ') s++;
      while (e > s && info.norm[e - 1] === ' ') e--;
      if (e > s) {
        quote = info.norm.slice(s, e).slice(0, 1000);
        quotePos = s;
        const cStart = Math.max(0, s - 120);
        const cEnd = Math.min(info.norm.length, e + 120);
        // Sehr lange Auswahl: Kontext weglassen (Quote ist dann eindeutig)
        if (cEnd - cStart <= 1990) {
          quoteCtx = info.norm.slice(cStart, cEnd);
          quoteOff = s - cStart;
        }
      }
    }
  }
  // Fallback ohne Kontext (z. B. Auswahl außerhalb geladenen Inhalts)
  if (!quote) quote = (sel.toString() || '').replace(/\s+/g, ' ').trim();
  if (!quote) return;
  sqSelection = {
    quote,
    quoteCtx,
    quoteOff,
    quotePos,
    key: target.key || null,   // Inhalts-Wurzel der Auswahl (für die vorläufige Markierung)
    ctx: target.ctx || {},     // API-Felder (section_id bzw. deck_id/slide_*)
    label: target.label || null,
  };
  sqUpdateQuoteChip();
  // Dialog schon offen: neue Auswahl nach kurzer Ruhe direkt einfärben
  // (nicht während die Maus noch gedrückt ist)
  clearTimeout(sqPendingTimer);
  if (sqPendingKind()) sqPendingTimer = setTimeout(sqShowPendingWhenIdle, 500);
});

// ─── Vorläufige Markierung der aktuellen Auswahl ─────────────
// Solange ein Dialog offen ist, wird die gewählte Stelle (sqSelection)
// schon in dessen Farbe eingefärbt (blau = Frage, gelb = Notiz).
// Teil von sqApplyMarksToRoot → überlebt Re-Renders/Polling.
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
  // Browser-Auswahl aufheben: DOM wird umgebaut, die Farbe ersetzt sie
  const sel = window.getSelection();
  if (sel) sel.removeAllRanges();
  sqApplyMarks();
}

// ─── Markierungen der Fragen im Skript ────────────────────────
function sqNormalize(text) {
  return (text || '').replace(/\s+/g, ' ').trim();
}

// Unsichtbarer Hilfs-Text (KaTeX-MathML, Mermaid-SVG): wird bei der
// Quote-Extraktion UND bei der DOM-Suche identisch ignoriert → beide
// Seiten nutzen exakt dieselbe Textgrundlage (unabhängig davon, wie
// der Browser sel.toString() berechnet).
const SQ_AUX_SELECTOR = '.katex-mathml, svg, aside.notes, .sn-icon'; // aside.notes = Sprechernotizen (Folien, nur Dozenten); .sn-icon = 📝-Icons
function sqAuxTextFilter(node) {
  if (node.nodeType !== Node.TEXT_NODE) return NodeFilter.FILTER_SKIP;
  const p = node.parentElement;
  if (p && p.closest(SQ_AUX_SELECTOR)) return NodeFilter.FILTER_REJECT;
  return NodeFilter.FILTER_ACCEPT;
}

// Text-Karte des Abschnitts (nur sichtbarer Text): alle Text-Node in
// Dokumentreihenfolge + Volltext + normierter Volltext mit
// Offset-Karte (normalisierter Index → Originalindex).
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

// Whitespace + unsichtbare Zeichen (ZWSP, Invisible-Function, …):
// werden im Fallback-Match ignoriert, weil ältere Quotes (via
// Browser-sel.toString() erfasst) u. a. bei Formeln andere
// Leerzeichen enthalten können als der aktuelle DOM-Text.
const SQ_NS_RE = /[\s\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff]/;
const SQ_NS_RE_G = new RegExp(SQ_NS_RE.source, 'g');

// Range in Volltext-Koordinaten (Anfang/Ende im sqBuildTextMap-Volltext)
// in Start-/End-Node + Offset umwandeln.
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

// Suche die Quote im Abschnitts-Text (Whitespace-tolerant, best-effort).
// innerStart/innerLen: nur einen Teilbereich des Treffers zurückgeben
// (wenn die „Quote“ ein größerer Kontext ist, der die eigentliche
// Auswahl enthält); ohne innerLen wird der ganze Treffer markiert.
function sqFindQuoteIn(root, quote, innerStart = 0, innerLen = 0) {
  const target = sqNormalize(quote);
  if (!target) return null;
  // Beim Trimmen entfernte führende Leerzeichen (Kontext beginnt z. B. mit
  // „ “) aus dem Inner-Offset herausrechnen — sonst verrutscht die Markierung
  innerStart -= (quote || '').replace(/\s+/g, ' ').length - (quote || '').replace(/\s+/g, ' ').trimStart().length;
  const { nodes, norm, pos } = sqBuildTextMap(root);

  // Inner-Range normalisieren: ohne innerLen ist das ganze Ziel die
  // Quote (ältere Fragen ohne Kontext).
  const iStart = Math.max(0, Math.min(innerStart, target.length));
  const iLen = innerLen > 0
    ? Math.min(innerLen, target.length - iStart)
    : target.length - iStart;
  // Projektion des Inner-Range auf NS-Koordinaten (für den Fallback):
  // nsStart = Anzahl Nicht-NS-Zeichen vor dem Range, nsLen = Anzahl
  // Nicht-NS-Zeichen im Range.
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
    // Exakter Treffer: 1:1-Mapping, Inner-Range direkt verwendbar
    const from = idx + iStart;
    const to = from + iLen;
    if (to > from) {
      origStart = pos[from];
      origEnd = pos[to - 1] + 1;
    }
  } else {
    // Fallback: Whitespace/Unsichtbar-Zeichen ignorieren (repariert
    // ältere Quotes, deren Leerzeichen vom DOM-Text abweichen).
    // Der Inner-Range wird über die NS-Projektion auf den Treffer
    // gemappt – ohne das würde der komplette Kontext (statt der Quote)
    // markiert.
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

// ── Robuste Range-Grenzenlogik ─────────────────────────────────
// compareBoundaryPoints(how, other) wird bewusst NICHT verwendet:
// die Operandenreihenfolge ist unzuverlässig dokumentiert und hat
// hier zu einem Bug geführt (Overlap-Test hat nie gematcht).
// Stattdessen nur eindeutige Primitives: intersectsNode() +
// compareDocumentPosition().

// Ist ein Range invertiert (Ende vor Start, z. B. rechts→links gezogen)?
function sqRangeInverted(r) {
  const sc = r.startContainer, so = r.startOffset;
  const ec = r.endContainer, eo = r.endOffset;
  if (sc === ec) return eo < so;
  const rel = ec.compareDocumentPosition(sc);
  if (rel & Node.DOCUMENT_POSITION_FOLLOWING) return true; // sc liegt nach ec
  if (rel & Node.DOCUMENT_POSITION_CONTAINS) {
    // ec: Element, das sc (tiefer) enthält. Ende (ec, eo) liegt zwischen
    // den ec-Kindern; Start liegt im Unterbaum des Kinds c, das sc trägt.
    // Invertiert, wenn das Ende vor c beginnt (eo <= Index von c).
    let c = sc;
    while (c.parentNode !== ec && c.parentNode) c = c.parentNode;
    let k = 0;
    for (let x = ec.firstChild; x !== null && x !== c; x = x.nextSibling) k++;
    return eo <= k;
  }
  if (rel & Node.DOCUMENT_POSITION_CONTAINED_BY) {
    // sc: Element, das ec (tiefer) enthält. Start (sc, so) liegt zwischen
    // den sc-Kindern; Ende liegt im Unterbaum des Kinds c, das ec trägt.
    // Invertiert, wenn der Start nach c liegt (so > Index von c).
    let c = ec;
    while (c.parentNode !== sc && c.parentNode) c = c.parentNode;
    let k = 0;
    for (let x = sc.firstChild; x !== null && x !== c; x = x.nextSibling) k++;
    return so > k;
  }
  return false; // sc liegt vor ec
}

// Beginnt Node n am/nach dem Ende des Bereichs? (für Walk-Abbruch)
function sqNodeAtOrAfterRangeEnd(n, R) {
  const q = R.endContainer;
  if (n === q) return R.endOffset === 0;
  return !!(n.compareDocumentPosition(q) & Node.DOCUMENT_POSITION_PRECEDING);
}

// Auswahl-Text mit derselben Filterlogik extrahieren wie sqFindQuoteIn,
// damit die gespeicherte Quote später exakt im DOM auffindbar ist.
// Liefert zusätzlich die Offsets der Auswahl innerhalb des rohen
// Abschnitts-Volltexts. Invertierte Auswahl (rechts→links gezogen) wird
// zuerst normalisiert — der Overlap-Check funktioniert nur für start < end.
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
  // Inverse Offset-Karte: roher Index → normierter Index (weitere
  // Whitespace-Zeichen eines Laufs erben den Index des ersten)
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

// Atomare Strukturen (KaTeX inkl. Display-Formeln): die internen
// Spans sind positioniert und dürfen NICHT angefasst werden —
// Aufteilen/Verlegen würde das Rendering zerstören (Formel kollabiert
// zu einer Reihe von Zeichen). Berührt ein Mark-Bereich so ein
// Element, wird das ganze Element markiert (Bereich leicht geweitet).
const SQ_ATOMIC_SELECTOR = '.katex, .katex-display';
// Inline-Elemente dürfen als Ganzes umwrapt werden (auch bei nur
// teilweiser Abdeckung — Bereich wird auf das Element geweitet).
// Blockelemente werden stattdessen betreten (→ ggf. mehrere Marks).
const SQ_INLINE_TAGS = new Set([
  'A', 'ABBR', 'B', 'BR', 'BUTTON', 'CANVAS', 'CODE', 'DEL', 'EM',
  'EMBED', 'IMG', 'I', 'IFRAME', 'INS', 'KBD', 'LABEL', 'MARK', 'METER',
  'OBJECT', 'Q', 'S', 'SAMP', 'SMALL', 'SPAN', 'STRONG', 'SUB', 'SUP',
  'SVG', 'TIME', 'U', 'VAR', 'VIDEO',
]);

// Container, in denen Text-Node nur Formatierungs-Whitespace sind.
const SQ_STRUCT_TAGS = new Set([
  'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'COLGROUP', 'UL', 'OL', 'DL',
]);

// Inline-Element als Ganzes umwrappen? Nur wenn es komplett im Bereich
// liegt oder keinen markierbaren Text enthält (img, br, svg, …). Teilweise
// abgedeckte Elemente mit Text (em, strong, a, …) werden betreten → nur
// der ausgewählte Teil wird markiert. Eigene Markierungen werden immer
// betreten (Notiz- und Frage-Markierungen verschachteln sich exakt).
function sqWrapWhole(n, R) {
  if (n.matches('mark.sq-mark, mark.sn-mark')) return false;
  if (!(n.textContent || '').trim() || n.tagName.toUpperCase() === 'SVG') return true;
  const nr = document.createRange();
  nr.selectNode(n);
  return R.compareBoundaryPoints(Range.START_TO_START, nr) <= 0
    && R.compareBoundaryPoints(Range.END_TO_END, nr) >= 0;
}

// Wrappt den Bereich [start, end) in <mark class="sq-mark"> (Frage) bzw.
// <mark class="sn-mark"> (Notiz, kind 'sn').
// Zerlegt den Bereich in Pieces: Plain-Text-Node (an den Bereichs-
// grenzen aufgeteilt — sicher, gleicher Parent) und ganze Elemente
// (atomar/inline). Blockelemente werden nie als Ganzes umwrapt.
function sqWrapRange(root, start, end, qid, kind = 'sq') {
  const R = document.createRange();
  R.setStart(start.node, start.offset);
  R.setEnd(end.node, end.offset);

  // Phase 1: Entscheidungen in Dokumentreihenfolge sammeln (keine
  // DOM-Änderungen — sonst sähe der Live-TreeWalker die neuen Node)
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
    // Schon durch ein gesammeltes Anker-Element abgedeckt?
    let covered = false;
    for (let anc = n.parentElement; anc && anc !== root; anc = anc.parentElement) {
      if (collected.has(anc)) { covered = true; break; }
    }
    if (!covered) {
      if (R.intersectsNode(n)) {
        // n überlappt den Mark-Bereich
        if (n.nodeType === Node.TEXT_NODE) {
          // Whitespace direkt in Tabellen-/Listen-Struktur (zwischen
          // <tr>/<td>/<li>) nie wrappen — ein <mark> dort erzeugt eine
          // anonyme Tabellenzelle (→ "neue Zellen") bzw. kaputtes Layout.
          if (SQ_STRUCT_TAGS.has(n.parentNode.nodeName)) { n = walker.nextNode(); continue; }
          const len = n.nodeValue.length;
          const a = R.startContainer === n ? R.startOffset : 0;
          const b = R.endContainer === n ? R.endOffset : len;
          decisions.push({ node: n, a, b });
        } else if (n.matches('.aicampus-eq-num')) {
          // Gleichungsnummer nie mit-markieren: sie muss Flex-Geschwister
          // der Formel bleiben (sonst rutscht sie unter die Formel)
          collected.add(n);
        } else if (n.matches(SQ_ATOMIC_SELECTOR) || (SQ_INLINE_TAGS.has(n.tagName.toUpperCase()) && sqWrapWhole(n, R))) {
          decisions.push({ elem: n });
          collected.add(n);
        }
        // sonst: Blockelement → hinein (Kinder werden separat processed)
      } else if (sqNodeAtOrAfterRangeEnd(n, R)) {
        break; // n beginnt ab/nach Bereichsende → n und alle Folgenden liegen hinter dem Bereich
      }
    }
    n = walker.nextNode();
  }

  // Phase 2: Text-Node aufteilen, Pieces-Liste bauen (Dokumentenreihenfolge)
  const pieces = [];
  for (const d of decisions) {
    if (d.elem) {
      pieces.push(d.elem);
      continue;
    }
    let mid = d.node;
    if (d.a > 0) mid = mid.splitText(d.a);
    const midLen = mid.nodeValue.length;
    // splitText() liefert den REST nach dem Offset — mid behält das Stück
    // [0, d.b - d.a). Deshalb NICHT zuweisen (sonst würde der Rest nach
    // der Auswahl statt der Auswahl selbst markiert).
    if (d.b - d.a < midLen) mid.splitText(d.b - d.a);
    if (mid.nodeValue.length > 0) pieces.push(mid);
  }
  if (!pieces.length) return;

  // Phase 3: pro zusammenhängendem Piece-Lauf mit gleichem Parent
  // genau ein Mark (für Bereiche über mehrere Blöcke hinweg)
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

// Vorherige Markierungen entfernen (unwrappen) + Text-Node normalisieren
function sqUnwrapMarks(contentEl) {
  contentEl.querySelectorAll('mark.sq-mark, mark.sn-mark').forEach((m) => {
    const parent = m.parentNode;
    while (m.firstChild) parent.insertBefore(m.firstChild, m);
    parent.removeChild(m);
    parent.normalize();
  });
}

// Zitierte Stelle einer Frage im Abschnitt suchen.
// Mit Kontext: gefunden, wenn der Kontext (exakt oder whitespace-
// tolerant) noch im Skript vorkommt. Ist der Kontext veraltet (Skript
// wurde geändert), wird die Quote anhand des gespeicherten Umfelds
// wieder verortet (sqFindStaleQuote) – unmarkiert bleibt die Stelle
// nur, wenn die Quote mehrdeutig und kein Umfeld eindeutig genug ist,
// damit nie eine falsche Stelle markiert wird.
// Ohne Kontext (ältere Fragen): bare Quote.
function sqFindQuestionQuote(contentEl, q) {
  if (!q.quote) return null;
  if (q.quote_ctx) {
    const found = sqFindQuoteIn(contentEl, q.quote_ctx, q.quote_off || 0, q.quote.length);
    if (found) return found;
    return sqFindStaleQuote(contentEl, q);
  }
  return sqFindQuoteIn(contentEl, q.quote);
}

// Veralteter Kontext (Skript wurde seit der Frage-Anerstellung
// geändert): Die Quote selbst suchen und über das gespeicherte Umfeld
// (je 120 Zeichen vor/nach der Quote im Kontext) die wahrscheinlichste
// Stelle bestimmen. Markiert wird nur, wenn die Quote eindeutig ist
// ODER das beste Umfeld deutlich besser passt als ein zufälliger
// Treffer (LCS-Ähnlichkeit ≥ SQ_STALE_CTX_MIN_SIMILARITY).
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
  const ctx = (q.quote_ctx || '').replace(/\s+/g, ' '); // nicht trimmen: quote_off zählt ab Kontextanfang
  const off = Math.max(0, Math.min(q.quote_off || 0, Math.max(0, ctx.length - t.length)));
  if (ctx.slice(off, off + t.length) !== t) return null; // inkonsistente Daten
  let best = null;
  let bestScore = 0;
  for (const i of occ) {
    const score = sqCtxWindowSimilarity(ctx, off, t.length, norm, i);
    if (score > bestScore) { bestScore = score; best = i; }
  }
  if (best === null || bestScore < SQ_STALE_CTX_MIN_SIMILARITY) return null;
  return sqRangeFromFull(nodes, pos[best], pos[best + t.length - 1] + 1);
}

// Ähnlichkeit (LCS-Anteil) zwischen gespeichertem Umfeld (Kontext je
// 120 Zeichen vor/nach der Quote) und dem tatsächlichen Umfeld an
// einer Vorkommnis-Stelle im Abschnittstext.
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

// Länge der längsten gemeinsamen Teilsequenz (DP; Fenster ≤ 120 Zeichen).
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

// Markierungen (Fragen blau, Notizen gelb, vorläufige Auswahl) in einer
// Inhalts-Wurzel neu setzen. key: Schlüssel der Wurzel (QA_CFG.itemKey).
function sqApplyMarksToRoot(contentEl, key) {
  if (sqFlashState && sqFlashState.mdEl === contentEl) return; // aktives Flash
  sqUnwrapMarks(contentEl);
  if (QA_CFG.enabled && !QA_CFG.enabled()) { snPlaceIcons(contentEl); return; }
  const mode = sqMarkMode();
  const qaOn = (kind) => !QA_CFG.enabled || QA_CFG.enabled(kind);
  for (const q of (mode === 'none' || !qaOn('sq') ? [] : sqData)) {
    if (!q.quote) continue;
    if (mode === 'mine' && !q.is_mine) continue;
    if (sqFilter !== 'all' && q.status !== sqFilter) continue; // Status-Filter aus dem Dialog gilt auch für die Markierung
    const k = QA_CFG.itemKey(q);
    if (k != null && k !== key) continue; // null = in jeder Wurzel suchen (Alt-Fragen)
    const found = sqFindQuestionQuote(contentEl, q);
    if (found) sqWrapRange(contentEl, found.start, found.end, q.id);
  }
  // Private Notizen (gelb) — nach den Fragen, verschachteln sich ggf.
  if (snMarksOn() && qaOn('sn')) {
    for (const n of snData) {
      if (!n.quote || QA_CFG.itemKey(n) !== key) continue;
      const found = sqFindQuestionQuote(contentEl, n);
      if (found) sqWrapRange(contentEl, found.start, found.end, n.id, 'sn');
    }
  }
  // Vorläufige Markierung der aktuellen Auswahl (Dialog offen)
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

// ─── Navigation zwischen Skript und Fragen ───────────────────
function sqFlashEl(el, block = 'start') {
  // 'start' (Default): Anfang des Elements sichtbar (Fragen-Liste im Dialog);
  // 'center': Markierte Stelle im Zentrum (Richtung Skript)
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

// Aktives temporäres Flash (sqTemporaryFlash), falls eines läuft
let sqFlashState = null;

// Genau diese Stelle kurzzeitig markieren (unabhängig vom Markierungs-
// Modus, z. B. bei "keine markieren"), aufblitzen und danach den
// gewohnten Markierungs-Zustand wiederherstellen.
// show(mark): Markierung sichtbar machen (Default: hinscrollen + aufblitzen)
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

// Klick auf Frage/Notiz im Dialog → zur Stelle im Inhalt (Seiten-Hook)
function sqScrollToQuestion(q, kind = 'sq') { QA_CFG.jumpTo(q, kind); }

// Klick auf Markierung → Frage-Dialog öffnen + Thread hervorheben
// (innerste Markierung zählt; Notiz-Markierung/-Icon → Notizen-Dialog)
function sqOnContentClick(e) {
  const mark = e.target.closest('mark.sq-mark, mark.sn-mark, .sn-icon');
  if (!mark) return;
  if (!mark.classList.contains('sq-mark')) {
    const nid = parseInt((mark.getAttribute('data-qids') || '').split(',')[0]);
    snOpenDialog().then(() => snHighlight(nid));
    return;
  }
  const first = (mark.getAttribute('data-qids') || '').split(',')[0];
  if (!first) return;
  sqOpenDialog();
  const qid = parseInt(first);
  const q = sqData.find((x) => x.id === qid);
  if (!q) return;
  // Nur wechseln, wenn die Frage im aktiven Tab nicht sichtbar ist
  // (im Tab „Alle Fragen“ sind alle Fragen sichtbar → dort bleiben)
  if (sqActiveTab === 'mine' && !q.is_mine) sqSwitchTab('all');
  setTimeout(() => {
    // Nur im aktiven Tab suchen: Die eigene Frage steht in beiden Listen,
    // sqDialog.querySelector fände sonst ggf. die (versteckte) im anderen Tab
    const list = sqActiveTab === 'mine' ? document.getElementById('sq-body-mine') : document.getElementById('sq-body-all');
    const el = list.querySelector(`.sq-thread[data-sq-id="${qid}"]`);
    if (el) sqFlashEl(el);
  }, 80);
}

// ─── Private Notizen / Markierungen (nur für einen selbst) ─────
// Verortung im Text wie bei den Fragen (quote/quote_ctx/quote_off).
// Leerer Text = reine Markierung; ohne Auswahl = Notiz ohne Markierung.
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

// 📝-Icons am rechten Rand des Kapitels auf Höhe der jeweils ersten
// Markierung einer Notiz mit Text (nur Leseansicht, nicht Edit-Preview).
// Ein ResizeObserver hält sie bei Layout-Änderungen (Bilder, Resize) aktuell.
const snIconObserver = new ResizeObserver((entries) => {
  for (const e of entries) snPositionIcons(e.target);
});
// 📝-Icons: pro Notiz mit Text ein kleines Icon am rechten Rand des
// Containers (QA_CFG.iconContainer(root, mark): Skript = Kapitel-Body,
// Folien = die Folie) auf Höhe der ersten Markierung. Die Icons liegen ggf.
// innerhalb der Inhalts-Wurzel → per SQ_AUX_SELECTOR aus der Text-Karte
// ausgenommen. Positionen in Container-Koordinaten (Skalierung, z. B. durch
// Reveal, wird herausgerechnet).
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
    if (!box || !box.offsetHeight) continue; // unsichtbar (z. B. andere Folie) → später
    const b = box.getBoundingClientRect();
    const scale = b.height / box.offsetHeight || 1;
    let lastTop = -1e9;
    let shift = 0;
    for (const icon of icons) {
      const r = icon._mark.getBoundingClientRect();
      const h = r.height / scale;
      const top = Math.round((r.top - b.top) / scale + Math.max(0, (Math.min(h, 24) - 20) / 2));
      // Mehrere Notizen auf gleicher Höhe → nach links versetzen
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

// Sortierung: nach Position im Text (Kapitel-Reihenfolge, dann Position;
// Notizen ohne Kapitel zuerst) oder neueste zuerst
function snSorted() {
  const items = snData.slice();
  if (snSort.value === 'new') return items.sort((a, b) => b.created_at.localeCompare(a.created_at));
  // Seite liefert Sortierschlüssel (Zahlen-Array), dann Anlege-Zeitpunkt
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
  if (list.querySelector('.sn-edit-input')) return; // laufende Bearbeitung nicht verwerfen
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
    c.classList.add('hidden'); // reine Markierung: nur das Zitat anzeigen
  }
  return el;
}

// Notiz im Dialog anzeigen + kurz hervorheben
function snHighlight(id) {
  setTimeout(() => {
    const el = document.querySelector(`#sn-body .sn-item[data-sn-id="${id}"]`);
    if (el) sqFlashEl(el);
  }, 80);
}

function snOpenDialog(focusInput = false) {
  if (!sqDialog.classList.contains('hidden')) sqMarkSeen();
  sqDialog.classList.add('hidden'); // immer nur ein Dialog offen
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

// Neue Notiz / Markierung
const snInput = document.getElementById('sn-input');
// Notiz/Markierung zur aktuellen Auswahl (sqSelection) anlegen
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

// Markier-Button: nur sichtbar bei Text-Auswahl im Skript (oder offenem
// Dialog mit vorläufig eingefärbter Auswahl); setzt direkt eine Markierung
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
  // Markierungen ggf. einschalten, sonst wäre die neue unsichtbar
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

// Liste: Springen, Bearbeiten, Löschen (Event-Delegation)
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
      ta.remove(); // Bearbeitung beendet → Re-Render erlaubt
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

// API-Felder für neue Fragen/Notizen: Auswahl (Quote + Kontext) oder
// ohne Auswahl der Seiten-Default (Folien: aktuelle Folie)
function sqSelPayload() {
  const s = sqSelection && sqSelection.quote ? sqSelection : null;
  return {
    ...(s ? s.ctx : (QA_CFG.defaultCtx ? QA_CFG.defaultCtx() : {})),
    quote: s ? s.quote : '',
    quote_ctx: s && s.quoteCtx ? s.quoteCtx : null,
    quote_off: s && s.quoteOff ? s.quoteOff : 0,
  };
}

// ─── Start (nach Definition von QA_CFG durch die Seite) ───────
function qaInit() {
  sqMe = QA_CFG.me;
  sqMarkToggle.checked = sqMarksOn();
  sqAnonChipStyle();
  snMarkToggle.checked = snMarksOn();
  snSort.value = localStorage.getItem(sqKey('notesort')) === 'new' ? 'new' : 'pos';
  // Tab-Wahl pro Kurs persistieren (Default: „Alle Fragen“)
  sqSwitchTab(localStorage.getItem(sqKey('tab')) === 'mine' ? 'mine' : 'all');
  QA_CFG.readingRoot().addEventListener('click', sqOnContentClick);

  // Fragen + Notizen direkt laden → Markierungen sind sofort sichtbar
  snLoad();
  sqLoaded = true;
  sqLoad();
  sqMarkSeen(true);

  // Live (SSE, content-live.js): Fragen/Antworten geändert → nachladen;
  // in einem anderen Tab/Gerät gelesen → Zeitpunkt neu holen
  if (window.aicampusWatchContent) aicampusWatchContent(courseId, async (data) => {
    if (data.resync || data.entity_type === 'script_question_seen') sqMarkSeen(true);
    if ((data.resync || data.entity_type === 'script_question') && !sqPolling) {
      sqPolling = true;
      try { await sqLoad(); } finally { sqPolling = false; }
    }
  });

  // Polling bei sichtbarem Tab: alle 6 s bei offenem Dialog, sonst alle
  // 5 min als Fallback, falls der SSE-Stream hängt (Zahl am „?“-Button)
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
