/* Unsent chat messages (DM + AI panel): one draft per chat, survives page
   changes and is shared by all tabs (localStorage, cleared on logout).

     const draft = chatDraft("dm", textarea);
     draft.open(chatId);        // show the draft of this chat
     draft.set(chatId, "");     // sent → clear / failed → put back

   Typing is saved automatically. Changes fire "input" (→ autosize). */
window.chatDraft = function (name, input) {
  const key = `aicampus-draft-${name}-${document.getElementById("dm-panel").dataset.userId}`;
  let drafts = {}, current;

  function load() {
    try { drafts = JSON.parse(localStorage.getItem(key)) || {}; } catch { /* private → memory only */ }
  }
  function store(id, text) {
    load(); // other tabs write too
    if ((drafts[id] || "") === text) return;
    if (text) drafts[id] = text; else delete drafts[id];
    try { localStorage.setItem(key, JSON.stringify(drafts)); } catch { /* private */ }
  }
  function show() {
    const text = drafts[current] || "";
    if (input.value !== text) input.value = text; // unchanged → the cursor stays
    input.dispatchEvent(new Event("input"));
  }
  input.addEventListener("input", () => { if (current !== undefined) store(current, input.value); });
  window.addEventListener("storage", (e) => { // changed or sent in another tab
    if (e.key !== key) return;
    load();
    if (current !== undefined) show();
  });
  document.addEventListener("htmx:beforeRequest", (e) => {
    if (e.detail.requestConfig.path !== "/api/auth/logout") return;
    try { localStorage.removeItem(key); } catch { /* private */ }
  });

  return {
    open(id) { current = id; load(); show(); },
    set(id, text) { store(id, text); if (id === current) show(); },
  };
};
