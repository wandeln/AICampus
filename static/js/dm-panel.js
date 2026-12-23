/* ──────────────────────────────────────────────────────────────────
   DM panel: messages popup in the navbar (1:1 + group chats).

   Chat list on the left, history on the right (analogous to the course forum). Realtime:
   polling (list 15 s, active chat 4 s) + SSE event "dm_message"
   from the notification stream (hook: window.dmOnSseEvent, cf. base.html).
   Mobile: fullscreen at the screen edges, master-detail via the
   .mobile-viewing class (CSS in main.css).
   ────────────────────────────────────────────────────────────────── */
(function () {
  const panel = document.getElementById("dm-panel");
  if (!panel) return;

  const currentUserId = Number(panel.dataset.userId) || 0;
  const $ = (id) => document.getElementById(id);

  const state = {
    open: false,
    chats: [],
    activeChatId: null,
    pendingChat: null, // just-created 1:1 chat (no messages yet,
    // hence not in the list yet — do not drop it from the list for now)
    lastMsgId: 0,
    readUpTo: 0,
    renderedIds: new Set(),
    msgTimer: null,
    pollingMsgs: false,
    dialogMode: null, // "create" | "manage" | "view"
    selectedUserIds: [],
    selectedUsers: {}, // id → user dict (for the "Selected" section)
    searchTimer: null,
    pinned: false, // desktop: panel pinned at the bottom right (stays open
    // across page changes — state in localStorage)
    pinSize: { w: 420, h: 540 },
    restoreChatId: null, // on restore after page change: open chat as soon as
    // the first chat list is there (one fetch instead of two)
  };

  const PIN_KEY = "aicampus-dm-pin";
  function loadPinState() {
    try {
      const s = JSON.parse(localStorage.getItem(PIN_KEY) || "null");
      if (s && typeof s === "object") return s;
    } catch { /* broken/private → ignore */ }
    return null;
  }
  function savePinState() {
    try {
      localStorage.setItem(PIN_KEY, JSON.stringify({
        pinned: state.pinned,
        // Visibility: a pinned window should stay across page changes
        // as the user currently sees it (open or hidden).
        open: state.open,
        w: state.pinSize.w,
        h: state.pinSize.h,
        chatId: state.activeChatId,
      }));
    } catch { /* private → no remembering */ }
  }
  function applyPinStyle() {
    panel.classList.toggle("dm-pinned", state.pinned);
    panel.style.width = state.pinned ? state.pinSize.w + "px" : "";
    panel.style.height = state.pinned ? state.pinSize.h + "px" : "";
    updateNarrow();
    // Pin (not pinned) bluish, pin-off (pinned) plain gray.
    const btn = $("dm-pin-btn");
    if (btn) btn.classList.toggle("bg-blue-50", !state.pinned);
    if (btn) btn.classList.toggle("text-blue-600", !state.pinned);
    if (btn) btn.classList.toggle("text-gray-400", state.pinned);
    // Icon: pin ↔ pin-off (struck through)
    const pinIco = btn && btn.querySelector(".dm-pin-ico");
    const unpinIco = btn && btn.querySelector(".dm-unpin-ico");
    if (pinIco) pinIco.classList.toggle("hidden", state.pinned);
    if (unpinIco) unpinIco.classList.toggle("hidden", !state.pinned);
    if (btn) btn.title = state.pinned
      ? _("Unpin: window becomes a centered pop-up again")
      : _("Pin: window stays open at the bottom right, even when changing pages");
  }
  // Pinned + narrow: master-detail (list OR history), otherwise
  // the history would be uselessly narrow below ~560px (analogous to forum/mobile mode).
  // Only measure when the panel is visible — hidden has offsetWidth 0
  // and would wrongly report "narrow" (bug on restore).
  function updateNarrow() {
    if (!state.open || panel.offsetWidth === 0) return;
    panel.classList.toggle("narrow", state.pinned && panel.offsetWidth < 560);
  }
  window.dmTogglePin = () => {
    state.pinned = !state.pinned;
    applyPinStyle();
    savePinState();
  };

  async function api(url, opts) {
    const res = await fetch(url, Object.assign({ credentials: "same-origin" }, opts));
    if (!res.ok) {
      let msg = _("Error ({status})", { status: res.status });
      try {
        const d = await res.json();
        if (d.detail) msg = typeof d.detail === "string" ? d.detail : _("Error ({status})", { status: res.status });
      } catch { /* non-JSON */ }
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return res.json();
  }

  // ─── Open / close ───────────────────────────────────────────────

  function setPanelOpen(open) {
    if (open === state.open) return;
    state.open = open;
    savePinState();
    panel.classList.toggle("hidden", !open);
    const btn = $("dm-btn");
    if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open) state.pendingChat = null;
    if (open) {
      // Close other navbar menus (a click on the bubble icon would otherwise
      // count as "from outside" for their outside handlers).
      if (typeof closeNotifMenu === "function") closeNotifMenu();
      if (typeof closeUserMenu === "function") closeUserMenu();
      if (typeof closeMobileMenu === "function") closeMobileMenu();
      if (window.aiClosePanel) aiClosePanel(); // DM or AI, never both
      loadChats().catch(() => {});
      // Messages that arrived in the active chat during the
      // closed phase: reload immediately instead of waiting for the first 4 s poll tick
      // (the badge would otherwise be faster than the history).
      if (state.activeChatId != null) pollActiveMessages();
      updateNarrow(); // only now visible → width can really be measured
    } else if (state.dialogMode) {
      dmCloseNewChat();
    }
    scheduleMsgPoll();
  }

  window.dmTogglePanel = () => setPanelOpen(!state.open);
  window.dmClosePanel = () => setPanelOpen(false);
  window.dmOpenPanel = (chatId) => {
    setPanelOpen(true);
    if (chatId) selectChat(Number(chatId));
  };

  // ─── Chat list + badge ──────────────────────────────────────────

  async function loadChats() {
    const chats = await api("/api/dm/chats");
    // An open, visible chat counts as seen — whoever has the conversation
    // right in front of them should not see a red badge on receipt, even
    // if the read-state commit still lags a tick behind.
    if (state.open && state.activeChatId != null && !document.hidden) {
      const active = chats.find((c) => c.id === state.activeChatId);
      if (active) active.unread_count = 0;
    }
    state.chats = chats;
    // Page-change restore: open the saved chat as soon as the list
    // is there (once; chat gone in the meantime → stay silent).
    if (state.restoreChatId != null) {
      const rid = state.restoreChatId;
      state.restoreChatId = null;
      if (chats.some((c) => c.id === rid)) {
        selectChat(rid);
      } else {
        // No access / chat gone: reset the loading text to the default
        // empty view.
        $("dm-chat-empty").textContent = CHAT_EMPTY_TEXT;
      }
    }
    updateBadge();
    if (state.open) {
      renderChatList();
      const active = state.chats.find((c) => c.id === state.activeChatId);
      if (state.activeChatId != null && !active) {
        const pending = state.pendingChat && state.pendingChat.id === state.activeChatId;
        if (!pending) {
          // Active chat is gone (deleted or empty 1:1 chats that the
          // list hides) → back to the list
          state.activeChatId = null;
          state.pendingChat = null;
          state.readUpTo = 0;
          panel.classList.remove("mobile-viewing");
          savePinState(); // otherwise a page change reopens the vanished chat
          showChatEmpty();
          scheduleMsgPoll();
        }
        // pending: chat just created, first message still pending —
        // conversation stays open until the chat appears in the list.
      } else if (active) {
        state.pendingChat = null;
        renderChatHeader(active);
      }
    }
  }

  function updateBadge() {
    const total = state.chats.reduce((sum, c) => sum + (c.unread_count || 0), 0);
    const badge = $("dm-badge");
    if (!badge) return;
    badge.textContent = total > 99 ? "99+" : String(total);
    badge.classList.toggle("hidden", total === 0);
    badge.classList.toggle("flex", total > 0);
  }

  function dmAvatarHtml(user, cls) {
    if (user && user.avatar) return `<img src="${escHtml(user.avatar)}" alt="" class="${cls} object-cover">`;
    return `<span class="${cls} bg-gray-200 flex items-center justify-center text-sm">👤</span>`;
  }

  function renderChatList() {
    const list = $("dm-chat-list");
    if (!list) return;
    if (!state.chats.length) {
      list.innerHTML =
        '<p class="text-sm text-gray-400 text-center py-8 px-4">' + _("No chats yet.") + '<br>' + _("Start a new one above!") + '</p>';
      return;
    }
    list.innerHTML = state.chats
      .map((c) => {
        const avatar = c.is_group
          ? `<span class="w-10 h-10 rounded-full bg-blue-100 text-blue-700 flex items-center justify-center shrink-0">👥</span>`
          : dmAvatarHtml(c.other, "w-10 h-10 rounded-full shrink-0");
        let preview;
        if (c.last_message) {
          const mine = c.last_message.user_id === currentUserId;
          const prefix = mine ? _("You") + ": " : c.is_group ? escHtml((c.last_message.name || "").split(" ")[0]) + ": " : "";
          // block: truncate (ellipsis) only works on block elements,
          // otherwise long words overflow the edge of the list.
          preview = `<span class="block text-xs text-gray-500 truncate">${prefix}${escHtml(c.last_message.content)}</span>`;
        } else {
          preview = '<span class="block text-xs text-gray-400 italic truncate">' + _("No messages yet") + '</span>';
        }
        const badge = c.unread_count
          ? `<span class="shrink-0 min-w-[18px] h-[18px] px-1 flex items-center justify-center rounded-full bg-red-500 text-white text-[11px] font-bold">${c.unread_count > 99 ? "99+" : c.unread_count}</span>`
          : "";
        const active = c.id === state.activeChatId;
        return `
          <button type="button" data-chat-id="${c.id}" onclick="dmSelectChat(${c.id})"
                  class="dm-chat-row w-full flex items-center gap-2.5 px-3 py-2.5 text-left transition ${active ? "bg-blue-50" : "hover:bg-gray-100"}">
            ${avatar}
            <span class="flex-1 min-w-0">
              <span class="flex items-center justify-between gap-2">
                <span class="text-sm font-semibold text-gray-800 truncate">${escHtml(c.name)}</span>
                <span class="text-[11px] text-gray-400 shrink-0">${escHtml(c.last_message ? c.last_message.label : "")}</span>
              </span>
              <span class="flex items-center gap-2">
                <span class="flex-1 min-w-0">${preview}</span>
                ${badge}
              </span>
            </span>
          </button>`;
      })
      .join("");
  }

  window.dmSelectChat = (id) => selectChat(id);

  // Only recolor the active row instead of re-rendering the whole list:
  // an innerHTML reset would tear the just-clicked button out of the DOM
  // before the click bubbles on — the outside-click handler would
  // then report "click outside" and close the panel.
  function markActiveRow() {
    document.querySelectorAll("#dm-chat-list .dm-chat-row").forEach((row) => {
      row.classList.toggle("bg-blue-50", Number(row.dataset.chatId) === state.activeChatId);
      row.classList.toggle("hover:bg-gray-100", Number(row.dataset.chatId) !== state.activeChatId);
    });
  }

  // Mobile: from the conversation back to the chat list.
  window.dmBackToList = () => {
    state.activeChatId = null;
    state.readUpTo = 0;
    panel.classList.remove("mobile-viewing");
    savePinState(); // otherwise a page change reopens the old chat
    showChatEmpty();
    scheduleMsgPoll();
  };

  // ─── Chat history ───────────────────────────────────────────────

  const CHAT_EMPTY_TEXT = _("No chat selected — select one on the left or start a new one.");
  function showChatEmpty() {
    $("dm-chat-title").textContent = "";
    $("dm-chat-subtitle").textContent = "";
    $("dm-chat-avatar").innerHTML = "";
    $("dm-chat-menu-btn").classList.add("hidden");
    $("dm-messages").classList.add("hidden");
    $("dm-composer").classList.add("hidden");
    $("dm-chat-empty").textContent = CHAT_EMPTY_TEXT;
    $("dm-chat-empty").classList.remove("hidden");
  }

  function renderChatHeader(chat) {
    $("dm-chat-title").textContent = chat.name;
    $("dm-chat-subtitle").textContent = chat.is_group
      ? chat.members.map((m) => m.name).join(", ")
      : (chat.other && chat.other.username ? "@" + chat.other.username : "");
    $("dm-chat-avatar").innerHTML = chat.is_group
      ? '<span class="w-9 h-9 rounded-full bg-blue-100 text-blue-700 flex items-center justify-center">👥</span>'
      : dmAvatarHtml(chat.other, "w-9 h-9 rounded-full");
    // Menu only for groups: 1:1s can be neither renamed nor left.
    const hasMenu = !!chat.is_group;
    $("dm-chat-menu-btn").classList.toggle("hidden", !hasMenu);
    if (hasMenu) {
      $("dm-menu-rename").classList.toggle("hidden", !chat.can_manage);
    }
  }

  // ⋯ menu → members dialog (manage if creator, otherwise view only).
  window.dmMenuMembers = () => {
    const chat = state.chats.find((c) => c.id === state.activeChatId);
    if (!chat) return;
    $("dm-chat-menu").classList.add("hidden");
    dmOpenNewChat(chat.can_manage ? "manage" : "view");
  };

  const draft = chatDraft("dm", $("dm-input")); // unsent text per chat

  async function selectChat(chatId, chatDict) {
    state.activeChatId = chatId;
    state.pendingChat = chatDict || null;
    state.lastMsgId = 0;
    state.readUpTo = 0;
    state.renderedIds = new Set();
    savePinState(); // pinned window: chat survives page change
    panel.classList.add("mobile-viewing");
    markActiveRow();
    const chat = chatDict || state.chats.find((c) => c.id === chatId);
    renderChatHeader(chat || { name: "…", is_group: false, members: [], can_manage: false });
    // Loading state (as in the forum): instead of empty history + empty list
    // briefly "Loading messages …", then the real content.
    const emptyEl = $("dm-chat-empty");
    emptyEl.textContent = _("Loading messages …");
    emptyEl.classList.remove("hidden");
    $("dm-messages").classList.add("hidden");
    $("dm-composer").classList.add("hidden");
    $("dm-messages").innerHTML = "";
    scheduleMsgPoll();
    try {
      const msgs = await api(`/api/dm/chats/${chatId}/messages`);
      if (state.activeChatId !== chatId) return; // switched to another chat in the meantime
      emptyEl.classList.add("hidden");
      $("dm-messages").classList.remove("hidden");
      $("dm-composer").classList.remove("hidden");
      draft.open(chatId);
      appendMessages(msgs, true);
      markChatRead();
    } catch (e) {
      if (state.activeChatId !== chatId) return; // switched to another chat in the meantime
      if (e.status === 403 || e.status === 404) {
        // No access / chat no longer exists (e.g. old deep link):
        // simply the normal empty view, no loading text forever.
        state.activeChatId = null;
        state.readUpTo = 0;
        panel.classList.remove("mobile-viewing");
        savePinState();
        showChatEmpty();
        return;
      }
      emptyEl.textContent = _("Messages could not be loaded.");
      showToast(e.message, "error");
    }
  }

  // Reaction bar (messenger style): on hover at the top right of the
  // message; the 8 most common emojis directly, "…" opens the full
  // picker (emoji-picker.js). On touch devices via tap (see init).
  function dmReactionBarHtml() {
    const emojis = (window.EMOJIS_QUICK || [])
      .map((e) => `<button type="button" class="react-emoji w-7 h-7 flex items-center justify-center rounded-md hover:bg-gray-100 transition text-base leading-none" data-emoji="${e}">${e}</button>`)
      .join("");
    return `<div class="react-bar absolute -top-3 right-0 z-10 flex items-center gap-0.5 bg-white border border-gray-200 rounded-lg shadow-md px-1 py-0.5
                   opacity-0 group-hover:opacity-100 pointer-events-none group-hover:pointer-events-auto transition">
      ${emojis}
      <button type="button" class="react-more w-7 h-7 flex items-center justify-center rounded-md hover:bg-gray-100 transition text-gray-400 text-sm leading-none" title="${_("More emojis")}">⋯</button>
    </div>`;
  }

  function dmMessageEl(m) {
    const el = document.createElement("div");
    el.className = "dm-message relative flex gap-3 group";
    el.dataset.msgId = m.id;
    // Avatar/name → profile (as in the forum). "unknown" = deleted user.
    const profile = m.username && m.username !== "unknown" ? `/u/${encodeURIComponent(m.username)}` : null;
    const avatar = profile
      ? `<a href="${profile}" title="${escHtml(_("Profile of {name}", { name: m.name }))}" class="block shrink-0 mt-0.5 hover:opacity-80 transition">${dmAvatarHtml(m, "w-9 h-9 rounded-full")}</a>`
      : dmAvatarHtml(m, "w-9 h-9 rounded-full shrink-0 mt-0.5");
    const name = profile
      ? `<a href="${profile}" class="text-sm font-semibold text-gray-800 shrink-0 hover:opacity-80 transition" title="${escHtml(_("Profile of {name}", { name: m.name }))}">${escHtml(m.name)}${m.is_self ? ' <span class="text-gray-400 font-normal">(' + _("you") + ')</span>' : ""}</a>`
      : `<span class="text-sm font-semibold text-gray-800">${escHtml(m.name)}${m.is_self ? ' <span class="text-gray-400 font-normal">(' + _("you") + ')</span>' : ""}</span>`;
    el.innerHTML = `
      ${avatar}
      <span class="flex-1 min-w-0">
        <span class="flex items-center gap-2 flex-wrap">
          ${name}
          <span class="text-xs text-gray-400">${new Date(m.created_at).toLocaleString(uiLang, { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" })}</span>
        </span>
        <span class="dm-content block text-sm text-gray-700 break-words mt-0.5"></span>
        <span class="dm-reactions flex flex-wrap gap-1 mt-1 hidden"></span>
      </span>
      ${dmReactionBarHtml()}
    `;
    renderDmReactions(el.querySelector(".dm-reactions"), m.reactions);
    const md = el.querySelector(".dm-content");
    // Same markdown rendering as forum/script (breaks: line breaks are kept).
    el._renderDone = renderMarkdown(m.content, md, { breaks: true }).catch((e) => {
      console.warn("DM: Markdown-Rendering fehlgeschlagen", e);
      md.textContent = m.content;
    });
    return el;
  }

  // ─── Emoji reactions (messenger style) ─────────────────────────

  function dmReactionChipsHtml(reactions) {
    return reactions
      .map((r) => {
        const names = (r.users || []).map((u) => escHtml(u.name)).join(", ");
        return `<button type="button" class="react-chip inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-xs border transition ${
          r.mine ? "bg-blue-50 border-blue-300 text-blue-700" : "bg-gray-100 border-gray-200 text-gray-600 hover:bg-gray-200"
        }" data-emoji="${r.emoji}" title="${names}">${r.emoji} <span class="font-semibold">${r.count}</span></button>`;
      })
      .join("");
  }

  function renderDmReactions(container, reactions) {
    if (!container) return;
    container.innerHTML = dmReactionChipsHtml(reactions || []);
    container.classList.toggle("hidden", !(reactions || []).length);
  }

  function updateDmReactionsDom(messageId, reactions) {
    const el = document.querySelector(`#dm-messages .dm-message[data-msg-id="${messageId}"]`);
    if (!el) return; // not rendered yet (older page) — the next (re)load shows it
    renderDmReactions(el.querySelector(".dm-reactions"), reactions);
  }

  async function dmToggleReaction(messageId, emoji) {
    if (state.activeChatId == null) return;
    try {
      const res = await api(`/api/dm/chats/${state.activeChatId}/messages/${messageId}/reactions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ emoji }),
      });
      updateDmReactionsDom(messageId, res.reactions);
    } catch (e) {
      showToast(e.message, "error");
    }
  }

  async function refreshDmReactions(messageId) {
    if (state.activeChatId == null) return;
    try {
      const res = await api(`/api/dm/chats/${state.activeChatId}/messages/${messageId}/reactions`);
      updateDmReactionsDom(messageId, res.reactions);
    } catch { /* no network — the next poll/load shows the state */ }
  }

  function dmIsNearBottom() {
    const list = $("dm-messages");
    return list.scrollHeight - list.scrollTop - list.clientHeight < 120;
  }

  function scrollToBottom() {
    const list = $("dm-messages");
    list.scrollTop = list.scrollHeight;
  }

  function appendMessages(msgs, forceScroll) {
    const list = $("dm-messages");
    const fresh = msgs.filter((m) => !state.renderedIds.has(m.id));
    if (!fresh.length) return;
    const stick = forceScroll || dmIsNearBottom();
    for (const m of fresh) {
      state.renderedIds.add(m.id);
      list.appendChild(dmMessageEl(m));
    }
    state.lastMsgId = Math.max(state.lastMsgId, ...fresh.map((m) => m.id));
    if (stick) {
      // Scroll only after the markdown rendering (otherwise "inflate" effect,
      // as in the forum): wait for every render promise, then scroll again.
      Array.from({ length: fresh.length }).forEach((_, i) => {
        const el = list.children[list.children.length - fresh.length + i];
        if (el && el._renderDone) el._renderDone.then(() => scrollToBottom());
        else scrollToBottom();
      });
    }
  }

  // Advance read state (only forward, never back; the server upserts
  // the state). In addition: own dm_message notifications of the chat
  // are marked as read server-side on message fetch (auto-read).
  function markChatRead() {
    if (state.activeChatId == null || state.lastMsgId <= state.readUpTo) return;
    state.readUpTo = state.lastMsgId;
    fetch(`/api/dm/chats/${state.activeChatId}/read?up_to_id=${state.readUpTo}`, {
      method: "POST",
      credentials: "same-origin",
    }).catch(() => {});
    const chat = state.chats.find((c) => c.id === state.activeChatId);
    if (chat && chat.unread_count) {
      chat.unread_count = 0;
      renderChatList();
      updateBadge();
    }
  }

  // ─── Polling + SSE ──────────────────────────────────────────────

  async function pollActiveMessages() {
    if (document.hidden || state.pollingMsgs || state.activeChatId == null) return;
    state.pollingMsgs = true;
    try {
      const after = state.lastMsgId ? `?after_id=${state.lastMsgId}` : "";
      const chatId = state.activeChatId;
      const msgs = await api(`/api/dm/chats/${chatId}/messages${after}`);
      if (state.activeChatId !== chatId) return;
      const fresh = msgs.filter((m) => !state.renderedIds.has(m.id));
      if (fresh.length) {
        appendMessages(msgs, false);
        markChatRead();
      }
    } catch { /* no network — next tick */ } finally {
      state.pollingMsgs = false;
    }
  }

  function scheduleMsgPoll() {
    clearInterval(state.msgTimer);
    if (state.open && state.activeChatId != null) {
      state.msgTimer = setInterval(pollActiveMessages, 4000);
    }
  }

  // Forwarded here from the notification stream (base.html).
  window.dmOnSseEvent = (p) => {
    if (!p || !p.event) return;
    if (p.event === "dm_message") {
      if (!document.hidden) loadChats().catch(() => {});
      // Reload immediately instead of resetting the 4 s timer and waiting.
      if (state.open && p.chat_id === state.activeChatId) pollActiveMessages();
    } else if (p.event === "dm_reaction") {
      // Reaction change on an older message (does not show up in the poll,
      // which only fetches id > lastMsgId) → reload the reactions of this message.
      if (state.open && p.chat_id === state.activeChatId) refreshDmReactions(p.message_id);
    } else if (p.event === "read") {
      if (!document.hidden) loadChats().catch(() => {});
    }
  };

  // ─── Sending ────────────────────────────────────────────────────

  async function dmSend() {
    const chatId = state.activeChatId;
    const content = $("dm-input").value.trim();
    if (!content || chatId == null) return;
    draft.set(chatId, "");
    try {
      const msg = await api(`/api/dm/chats/${chatId}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content }),
      });
      if (state.activeChatId === chatId) appendMessages([msg], true);
    } catch (e) {
      draft.set(chatId, content);
      showToast(e.message, "error");
    }
  }

  // ─── New chat / members dialog ──────────────────────────────────

  function dmOpenNewChat(mode) {
    if (!state.open) setPanelOpen(true);
    state.dialogMode = mode;
    state.selectedUserIds = [];
    state.selectedUsers = {};
    $("dm-selected-users").innerHTML = "";
    $("dm-selected-users").classList.add("hidden");
    $("dm-new-chat").classList.remove("hidden");
    $("dm-new-chat-title").textContent =
      mode === "create" ? _("New chat") : mode === "manage" ? _("Manage members") : _("Members");
    $("dm-search-input").value = "";
    $("dm-group-name").value = "";
    $("dm-group-name-row").classList.add("hidden");
    $("dm-search-input").classList.toggle("hidden", mode === "view");
    $("dm-create-chat-btn").classList.add("hidden");
    $("dm-member-list").classList.toggle("hidden", mode === "create");
    $("dm-member-list").innerHTML =
      mode === "view" ? '<p class="text-sm text-gray-400 text-center py-4">' + _("Loading members …") + '</p>' : "";
    $("dm-dialog-hint").textContent =
      mode === "create"
        ? _("Search for people. One selected = direct message, several = group.")
        : mode === "manage"
        ? _("Remove members or search for new ones.")
        : "";
    $("dm-search-results").innerHTML = "";
    $("dm-search-results").classList.toggle("hidden", mode === "view");
    if (mode !== "create") renderMemberList();
    if (mode !== "view") $("dm-search-input").focus();
    updateCreateButton();
  }

  window.dmOpenNewChat = (mode) => dmOpenNewChat(mode || "create");
  window.dmCloseNewChat = () => {
    state.dialogMode = null;
    $("dm-new-chat").classList.add("hidden");
  };

  function renderMemberList() {
    const chat = state.chats.find((c) => c.id === state.activeChatId);
    const list = $("dm-member-list");
    if (!chat) { list.innerHTML = ""; return; }
    const canManage = chat.can_manage;
    list.innerHTML = chat.members
      .map((m) => {
        const self = m.id === currentUserId;
        const removeBtn =
          canManage && !self
            ? `<button type="button" onclick="dmRemoveMember(${m.id})" class="text-gray-300 hover:text-red-500 transition" title="${_("Remove")}">✕</button>`
            : "";
        return `
          <div class="flex items-center gap-2.5 px-2 py-1.5">
            ${dmAvatarHtml(m, "w-8 h-8 rounded-full shrink-0")}
            <span class="flex-1 min-w-0 text-sm truncate">${escHtml(m.name)}${self ? ' <span class="text-gray-400">(' + _("you") + ')</span>' : ""}</span>
            ${removeBtn}
          </div>`;
      })
      .join("");
  }

  window.dmRemoveMember = async (userId) => {
    if (state.activeChatId == null) return;
    try {
      // res.deleted = the CHAT was deleted (no members left),
      // not "member removed" — always fetch fresh data from the server,
      // otherwise the list keeps rendering from the old state.chats.
      await api(`/api/dm/chats/${state.activeChatId}/members/${userId}`, { method: "DELETE" });
      await loadChats();
      const chat = state.chats.find((c) => c.id === state.activeChatId);
      if (!chat) {
        dmCloseNewChat(); // chat is gone (deleted or left)
        return;
      }
      renderMemberList();
      renderChatHeader(chat);
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  window.dmAddMember = async (userId) => {
    if (state.activeChatId == null) return;
    try {
      await api(`/api/dm/chats/${state.activeChatId}/members`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: userId }),
      });
      await loadChats();
      renderMemberList();
      const chat = state.chats.find((c) => c.id === state.activeChatId);
      if (chat) renderChatHeader(chat);
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  window.dmRenameChat = async () => {
    const chat = state.chats.find((c) => c.id === state.activeChatId);
    if (!chat) return;
    const name = prompt(_("New name:"), chat.name);
    if (name == null || !name.trim() || name.trim() === chat.name) return;
    try {
      await api(`/api/dm/chats/${chat.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name.trim() }),
      });
      await loadChats();
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  window.dmLeaveChat = async () => {
    const chat = state.chats.find((c) => c.id === state.activeChatId);
    if (!chat) return;
    if (!confirm(chat.is_group ? _("Really leave group \"{name}\"?", { name: chat.name }) : _("Really leave chat \"{name}\"?", { name: chat.name }))) return;
    try {
      const res = await api(`/api/dm/chats/${chat.id}/members/${currentUserId}`, { method: "DELETE" });
      if (res.deleted) {
        state.activeChatId = null;
        panel.classList.remove("mobile-viewing");
        savePinState();
        await loadChats();
        showChatEmpty();
      } else {
        await loadChats();
      }
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  function dmToggleChatMenu() {
    $("dm-chat-menu").classList.toggle("hidden");
  }
  window.dmToggleChatMenu = dmToggleChatMenu;

  // ─── User search + create ───────────────────────────────────────

  async function dmSearchUsers() {
    const q = $("dm-search-input").value.trim();
    const results = $("dm-search-results");
    if (!q) {
      results.innerHTML = '<p class="text-sm text-gray-400 text-center py-3">' + _("Enter a name or @username …") + '</p>';
      return;
    }
    try {
      const data = await api(`/api/users/search?q=${encodeURIComponent(q)}`);
      // Cache for the "Selected" section (name/avatar across the search)
      for (const u of data.users) state.selectedUsers[u.id] = u;
      results.innerHTML = data.users.length
        ? data.users
            .map((u) => {
              const selected = state.selectedUserIds.includes(u.id);
              const inChat = state.dialogMode === "manage";
              const action = inChat
                ? `<button type="button" onclick="dmAddMember(${u.id})" class="text-blue-600 hover:text-blue-800 text-sm font-semibold" title="${_("Add")}">+</button>`
                : `<input type="checkbox" ${selected ? "checked" : ""} class="w-4 h-4 accent-blue-600 pointer-events-none">`;
              return `
                <div class="flex items-center gap-2.5 px-2 py-1.5 rounded-lg hover:bg-gray-100 transition cursor-pointer ${selected ? "bg-blue-50" : ""}"
                     onclick="dmToggleUserRow(${u.id}, this)">
                  ${dmAvatarHtml(u, "w-8 h-8 rounded-full shrink-0")}
                  <span class="flex-1 min-w-0">
                    <span class="block text-sm font-medium truncate">${escHtml(u.name)}</span>
                    <span class="block text-xs text-gray-400 truncate">@${escHtml(u.username)}</span>
                  </span>
                  ${action}
                </div>`;
            })
            .join("")
        : '<p class="text-sm text-gray-400 text-center py-3">' + _("No results.") + '</p>';
    } catch {
      results.innerHTML = '<p class="text-sm text-red-500 text-center py-3">' + _("Search failed.") + '</p>';
    }
  }

  // Click on the whole row (not only the checkbox) toggles the selection.
  window.dmToggleUserRow = (userId, row) => {
    const i = state.selectedUserIds.indexOf(userId);
    const next = i === -1;
    const cb = row.querySelector("input[type=checkbox]");
    if (cb) cb.checked = next;
    if (next && i === -1) state.selectedUserIds.push(userId);
    // Cache addition: do NOT delete — the cache only serves as a name/avatar
    // lookup across the search; if it were gone after deactivating,
    // re-activating would show "User #id".
    if (!next && i !== -1) state.selectedUserIds.splice(i, 1);
    row.classList.toggle("bg-blue-50", next);
    renderSelectedUsers();
    updateCreateButton();
  };

  // "Selected" section (create mode only): the chosen people stay
  // visible even if new search results replace the result list —
  // otherwise you could no longer see who is already in the group.
  function renderSelectedUsers() {
    const box = $("dm-selected-users");
    if (!box) return;
    const show = state.dialogMode === "create" && state.selectedUserIds.length > 0;
    box.classList.toggle("hidden", !show);
    if (!show) { box.innerHTML = ""; return; }
    box.innerHTML =
      `<p class="px-2 pb-0.5 text-[11px] font-semibold uppercase tracking-wide text-blue-700">${_("Selected ({n})", { n: state.selectedUserIds.length })}</p>` +
      state.selectedUserIds
        .map((id) => {
          const u = state.selectedUsers[id];
          const name = u ? escHtml(u.name) : "User #" + id;
          const username = u ? escHtml(u.username) : "";
          return `
            <div class="flex items-center gap-2.5 px-2 py-1.5 rounded-lg bg-white">
              ${dmAvatarHtml(u, "w-8 h-8 rounded-full shrink-0")}
              <span class="flex-1 min-w-0 text-sm truncate">${name}${username ? ` <span class="text-gray-400">@${username}</span>` : ""}</span>
              <button type="button" onclick="dmRemoveSelected(${id})" class="text-gray-300 hover:text-red-500 transition" title="${_("Remove from selection")}">✕</button>
            </div>`;
        })
        .join("");
  }

  // ✕ in the "Selected" section: remove person (also from the result list).
  window.dmRemoveSelected = (userId) => {
    const i = state.selectedUserIds.indexOf(userId);
    if (i === -1) return;
    state.selectedUserIds.splice(i, 1);
    renderSelectedUsers();
    updateCreateButton();
    dmSearchUsers(); // result list: remove the checkmark again
  };

  window.updateCreateButton = function updateCreateButton() {
    const btn = $("dm-create-chat-btn");
    const n = state.selectedUserIds.length;
    if (state.dialogMode !== "create") return;
    btn.classList.toggle("hidden", n < 1);
    btn.disabled = n < 1 || (n >= 2 && !$("dm-group-name").value.trim());
    btn.textContent = n === 1 ? _("Start chat") : _("Create group");
    $("dm-group-name-row").classList.toggle("hidden", n < 2);
  };

  window.dmCreateChat = async () => {
    const ids = state.selectedUserIds;
    if (!ids.length) return;
    try {
      let chat;
      if (ids.length === 1) {
        chat = await api("/api/dm/chats", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ member_id: ids[0] }),
        });
      } else {
        const name = $("dm-group-name").value.trim();
        if (!name) { showToast(_("Please enter a group name."), "warning"); return; }
        chat = await api("/api/dm/chats/group", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, member_ids: ids }),
        });
      }
      dmCloseNewChat();
      await loadChats();
      selectChat(chat.id, chat);
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  // Entry point for profile/member/forum buttons.
  // dmStartChat(userId) or dmStartChat({ username }) (markdown references @username)
  window.dmStartChat = async (target) => {
    try {
      const chat = await api("/api/dm/chats", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(typeof target === "object" ? target : { member_id: target }),
      });
      setPanelOpen(true);
      await loadChats();
      selectChat(chat.id, chat);
    } catch (e) {
      showToast(e.message, "error");
    }
  };

  // ─── Init ───────────────────────────────────────────────────────

  (function init() {
    // Set the color state of the pin button immediately (blue = pin), even if
    // it has never been toggled.
    applyPinStyle();

    const composer = $("dm-composer");
    if (composer) composer.addEventListener("submit", (e) => { e.preventDefault(); dmSend(); });

    const input = $("dm-input");
    if (input) {
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          dmSend();
        }
      });
      input.addEventListener("input", () => {
        input.style.height = "";
        if (!input.value || !input.scrollHeight) return; // empty or not visible
        // scrollHeight includes the padding, but with border-box not the
        // border — without compensation the field shrinks on the first keystroke
        // and shows a mini scrollbar (as in the forum).
        const cs = getComputedStyle(input);
        const border = parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
        input.style.height = Math.min(input.scrollHeight + border, 120) + "px";
      });
    }

    // Emoji button in the composer: open picker, selection at cursor position.
    const emojiBtn = $("dm-emoji-btn");
    if (emojiBtn && input) {
      emojiBtn.addEventListener("click", () => {
        emojiPicker.open(emojiBtn, (emoji) => insertEmojiAtCursor(input, emoji));
      });
    }

    // Reactions: event delegation over the history (dynamic elements).
    // Chip or bar emoji = toggle own reaction; "…" in the
    // hover bar opens the full picker (emoji-picker.js).
    function closeDmReactionBars() {
      document.querySelectorAll("#dm-messages .react-bar.force-visible").forEach((b) => b.classList.remove("force-visible"));
    }
    $("dm-messages").addEventListener("click", (e) => {
      const chip = e.target.closest(".react-chip");
      if (chip) {
        const msgEl = chip.closest(".dm-message");
        if (msgEl) { dmToggleReaction(Number(msgEl.dataset.msgId), chip.dataset.emoji); closeDmReactionBars(); }
        return;
      }
      const barEmoji = e.target.closest(".react-emoji");
      if (barEmoji) {
        const msgEl = barEmoji.closest(".dm-message");
        if (msgEl) { dmToggleReaction(Number(msgEl.dataset.msgId), barEmoji.dataset.emoji); closeDmReactionBars(); }
        return;
      }
      const more = e.target.closest(".react-more");
      if (more) {
        const msgEl = more.closest(".dm-message");
        if (msgEl) emojiPicker.open(more, (emoji) => { dmToggleReaction(Number(msgEl.dataset.msgId), emoji); closeDmReactionBars(); });
        return;
      }
    });

    // Touch (no hover): tap on the message toggles the bar,
    // tap elsewhere/another message closes it.
    if (window.matchMedia("(hover: none)").matches) {
      $("dm-messages").addEventListener("click", (e) => {
        if (e.target.closest(".react-bar")) return; // bar interaction handled above
        const msgEl = e.target.closest(".dm-message");
        if (!msgEl) return;
        const bar = msgEl.querySelector(".react-bar");
        if (!bar) return;
        const wasVisible = bar.classList.contains("force-visible");
        closeDmReactionBars();
        if (!wasVisible) bar.classList.add("force-visible");
      });
    }

    const search = $("dm-search-input");
    if (search) {
      search.addEventListener("input", () => {
        clearTimeout(state.searchTimer);
        state.searchTimer = setTimeout(dmSearchUsers, 250);
      });
      search.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); dmSearchUsers(); }
      });
    }

    // Dialog backdrop: clicking it closes the dialog.
    const dialog = $("dm-new-chat");
    if (dialog) {
      dialog.addEventListener("click", (e) => {
        if (e.target === dialog) dmCloseNewChat();
      });
    }

    // Chat menu (⋯): click outside closes it.
    document.addEventListener("click", (e) => {
      const menu = $("dm-chat-menu");
      if (menu && !menu.classList.contains("hidden") &&
          !menu.contains(e.target) && !e.target.closest("#dm-chat-menu-btn")) {
        menu.classList.add("hidden");
      }
      // Panel: click outside (also on the navbar) closes it —
      // except when pinned (stays by definition on click)
      // or click in the emoji popover (lives in <body> above the panel,
      // see emoji-picker.js — would otherwise be "outside").
      // composedPath() = event path from dispatch time, stays valid
      // if the handler re-rendered the DOM in the meantime.
      if (!state.open || state.pinned) return;
      const path = typeof e.composedPath === "function" ? e.composedPath() : [e.target];
      const emojiPop = document.querySelector(".emoji-pop");
      if (emojiPop && path.includes(emojiPop)) return;
      const wrap = $("dm-wrap");
      if (!path.includes(panel) && !(wrap && path.includes(wrap))) setPanelOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (state.dialogMode) dmCloseNewChat();
      else if (state.open && !state.pinned) setPanelOpen(false);
    });

    // Resize handler (top left corner, pinned only): dragging enlarges
    // to the left/bottom. Pointer capture so that dragging does not abort outside the
    // small handle area.
    const resizeEl = $("dm-resize");
    if (resizeEl) {
      resizeEl.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const startX = e.clientX, startY = e.clientY;
        const startW = panel.offsetWidth, startH = panel.offsetHeight;
        try { resizeEl.setPointerCapture(e.pointerId); } catch { /* ignore */ }
        const move = (ev) => {
          const w = Math.min(960, Math.max(320, startW + (startX - ev.clientX)));
          const h = Math.min(window.innerHeight - 80, Math.max(320, startH + (startY - ev.clientY)));
          state.pinSize = { w, h };
          panel.style.width = w + "px";
          panel.style.height = h + "px";
          updateNarrow();
        };
        const up = () => {
          resizeEl.removeEventListener("pointermove", move);
          resizeEl.removeEventListener("pointerup", up);
          resizeEl.removeEventListener("pointercancel", up);
          savePinState();
        };
        resizeEl.addEventListener("pointermove", move);
        resizeEl.addEventListener("pointerup", up);
        resizeEl.addEventListener("pointercancel", up);
      });
    }
    // Viewport change (browser window): re-check the narrow threshold.
    window.addEventListener("resize", updateNarrow);

    // Keep the newest messages in view when the list shrinks (e.g. keyboard opened).
    let atBottom = true;
    $("dm-messages").addEventListener("scroll", () => { atBottom = dmIsNearBottom(); });
    new ResizeObserver(() => { if (atBottom) scrollToBottom(); }).observe($("dm-messages"));

    // Badge poll (15 s): always runs — the unread counter in the navbar
    // should be current even when the panel is closed. SSE (dm_message)
    // additionally updates immediately; polling is the fallback.
    setInterval(() => { if (!document.hidden) loadChats().catch(() => {}); }, 15000);

    // Deep link (e.g. from a notification): ?chat=<id>.
    // It takes priority over the saved state — an explicit
    // click on a specific chat counts more than the restore.
    const urlChat = Number(new URLSearchParams(window.location.search).get("chat")) || null;

    // Keep the pinned window across page changes (full reload):
    // state (pin, size, chat, visibility) from localStorage. The
    // chat to open is opened by loadChats() as soon as the list
    // is there (restoreChatId) → one fetch instead of two, no list glitch.
    const saved = loadPinState();
    if (saved && saved.pinned && window.matchMedia("(min-width: 640px)").matches) {
      state.pinned = true;
      if (saved.w && saved.h) state.pinSize = { w: saved.w, h: saved.h };
      applyPinStyle();
      const chatId = urlChat || (Number(saved.chatId) || null);
      if (chatId) {
        state.restoreChatId = chatId;
        // Gap until the chat list is there: show loading text immediately instead of
        // "No chat selected".
        $("dm-chat-empty").textContent = _("Loading messages …");
      }
      // Continue as the user left it — unless the deep link
      // explicitly demands a chat (then always make it visible).
      if (urlChat || saved.open !== false) setPanelOpen(true);
      else loadChats().catch(() => {});
      return;
    }

    loadChats().catch(() => {});
    if (urlChat) dmOpenPanel(urlChat);
  })();
})();
