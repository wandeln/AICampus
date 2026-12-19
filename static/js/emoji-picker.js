/* ──────────────────────────────────────────────────────────────────
   Emoji picker + emojis: shared by forum and DM panel.

   window.emojiPicker.open(anchorEl, onPick) → popover grid with all emojis
   window.EMOJIS_QUICK   → the 8 most common (for the reaction bar, which
                           is shown inline on message hover)
   window.insertEmojiAtCursor(textarea, emoji) → insert emoji at cursor position

   The popover (position: fixed, z above .dm-panel) closes on click
   outside, Escape or selection. Click targets are checked via composedPath
   — stays valid even if a handler renders DOM in between.
   No external picker plugin (KISS).
   ────────────────────────────────────────────────────────────────── */
(function () {
  "use strict";

  // Quick reactions (messenger convention: the 8 most common)
  const QUICK = ["👍", "❤️", "😂", "😮", "😢", "🙏", "🎉", "🔥"];

  const EMOJIS = [
    // Faces
    "😀","😃","😄","😁","😆","😅","🤣","😂","🙂","😉","😊","😇","🥰","😍","🤩","😘","😗","😚","😙","😋","😜","🤪","🤨","🧐","🤓","😎","🥳","😏","😒","😞","😔","😟","😕","🙁","😣","😖","😫","😩","🥺","😢","😭","😤","😠","😡","🤯","😳","🥵","🥶","😱","😨","😰","😥","🤗","🤔","🤭","🤫","🤥","😶","😐","😑","🙄","😯","😦","😮","😲","🥱","😴","🤤","😪","😷","🤒","🤕","🤢","🤮","🤧","😵","🤠","🤡","🥴","😈","👻","💀","👽","🤖",
    // Gestures
    "👍","👎","👌","🤌","🤏","✌️","🤞","🤟","🤘","🤙","👈","👉","👆","👇","☝️","✋","🤚","🖐️","🖖","👋","🫱","🫲","🤝","🙏","💪","✊","👊","🫰",
    // Animals & nature
    "🐶","🐱","🐭","🐹","🐰","🦊","🐻","🐼","🐨","🐯","🦁","🐮","🐷","🐸","🐵","🙈","🙉","🙊","🐔","🐧","🐦","🐤","🦆","🦅","🦉","🦇","🐺","🐴","🦄","🐝","🦋","🐌","🐞","🐢","🐍","🦖","🦕","🐙","🦀","🐬","🐳","🐋","🦈","🌸","🌹","🌺","🌷","🌻","🌼","🌿","🍀","🍁","🍂","🍄","🌈","☀️","⛅","☁️","❄️","⛄","☔","🌙","⭐","🌟","✨","⚡","🔥","💧","🌊",
    // Food & drink
    "🍏","🍎","🍊","🍋","🍌","🍉","🍇","🍓","🍒","🍑","🥭","🍍","🥥","🥝","🍅","🥑","🥦","🥕","🌽","🌶️","🥔","🍞","🥐","🥖","🧀","🥚","🍳","🥓","🍗","🍖","🌭","🍔","🍟","🍕","🥪","🌮","🌯","🍜","🍝","🍲","🍣","🍱","🥟","🍤","🍙","🍚","🍧","🍨","🍦","🥧","🧁","🍰","🎂","🍮","🍭","🍬","🍫","🍿","🍩","🍪","🥛","☕","🍵","🥤","🍺","🍻","🥂","🍷","🥃","🍸","🍹",
    // Sports & hobbies
    "⚽","🏀","🏈","⚾","🎾","🏐","🏉","🎱","🏓","🏸","🥊","🥋","🎽","🛹","🛼","⛸️","🎿","⛷️","🏂","🤸","🏌️","🏇","🧘","🏄","🏊","🤽","🚣","🧗","🚵","🚴","🏆","🥇","🥈","🥉","🏅","🎖️","🎫","🎟️","🎪","🤹","🎭","🩰","🎨","🎬","🎤","🎧","🎼","🎹","🥁","🎷","🎺","🎸","🎻","🎲","♟️","🎯","🎳","🎮","🎰","🧩",
    // Things
    "⌚","📱","💻","⌨️","🖥️","📷","📸","📹","🎥","📞","📺","📻","⏰","⌛","⏳","📡","🔋","🔌","💡","🔦","🕯️","🧯","💸","💵","💰","💳","💎","⚖️","🧰","🔧","🔨","⚙️","🧲","🪓","🔪","🗡️","⚔️","🛡️","⚗️","🔭","🔬","🧬","🧪","💊","💉","🩹","🚽","🚪","🛏️","🛋️","🪑","🖼️","🧸","🎁","🎈","🎉","🎊","🏮","🎐","🧧","✉️","📩","📨","📧","💌","📦","🏷️","📜","📄","📑","📊","📈","📉","📝","✏️","🖊️","✒️","📌","📍","📎","📏","📚","📖","🔗",
    // Symbols & colors
    "❤️","🧡","💛","💚","💙","💜","🖤","🤍","🤎","💔","❣️","💕","💞","💓","💗","💖","💘","💝","💟","💌","❤️‍🔥","💯","💢","💥","💫","💦","💨","💬","💭","🗯️","🔊","🔉","🔈","🔇","🔔","🔕","📣","📢","✅","❌","⭕","🛑","⛔","🚫","♻️","©️","®️","™️","➕","➖","➗","✖️","✔️","☑️","🔘","🔵","🔴","🟢","🟡","🟣","🟠","⚪","⚫","🟤","🔶","🔷","🔸","🔹","⬜","⬛",
    // Travel & places
    "🚗","🚕","🚙","🚌","🏎️","🚓","🚑","🚒","🚚","🚲","🛵","🏍️","🚨","✈️","🚀","🛸","🚁","⛵","🚤","🛶","🚢","⚓","🚦","🗺️","🏔️","⛰️","🌋","🗻","🏕️","🏖️","🏝️","🏟️","🎡","🎢","🎠","🏛️","🏗️","🏭","🏢","🏬","🏣","🏥","🏦","🏨","🏪","🏫","💒","🏠","🏡",
    // Flags (Europe + common)
    "🇩🇪","🇦🇹","🇨🇭","🇫🇷","🇬🇧","🇺🇸","🇪🇸","🇮🇹","🇳🇱","🇵🇹","🇵🇱","🇸🇪","🇳🇴","🇩🇰","🇫🇮","🇮🇪","🇧🇪","🇱🇺","🇨🇿","🇹🇷","🇯🇵","🇰🇷","🇨🇳","🇮🇳","🇧🇷","🇲🇽","🇦🇷","🇬🇷","🇵🇪","🇿🇦",
  ];

  // Fixed width inline (8 × 36 + 7 × 2 + 2 × 8 + 2 border): the project uses
  // the Tailwind Play CDN, which generates classes only when visible in the DOM,
  // asynchronously. Without a fixed width the position measurement on the
  // FIRST open would be wrong (grid still unstyled → popover as wide as the
  // viewport → picker at the left edge instead of above the anchor).
  const POP_WIDTH = 320;

  let pop = null;
  let state = { anchor: null, cb: null };

  function ensurePop() {
    if (pop) return pop;
    pop = document.createElement("div");
    pop.className = "emoji-pop fixed hidden bg-white border border-gray-200 rounded-xl shadow-xl overflow-hidden text-left";
    pop.style.zIndex = "100"; // above .dm-panel (z-60)
    pop.style.width = POP_WIDTH + "px";
    document.body.appendChild(pop);

    pop.addEventListener("click", (e) => {
      const cell = e.target.closest("[data-emoji]");
      if (!cell) return;
      const emoji = cell.dataset.emoji;
      const cb = state.cb;
      close();
      if (cb) cb(emoji);
    });

    // Click outside / Escape closes. composedPath = path from dispatch
    // time: stays valid even if a handler renders in between.
    document.addEventListener("click", (e) => {
      if (!pop || pop.classList.contains("hidden")) return;
      const path = typeof e.composedPath === "function" ? e.composedPath() : [e.target];
      if (path.includes(pop)) return;
      if (state.anchor && path.includes(state.anchor)) return;
      close();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") close();
    });
    return pop;
  }

  function renderGrid() {
    // max-height/overflow inline: here too, do not wait for JIT generation
    // (see POP_WIDTH). max-h-56/overflow-y-auto have the same effect.
    pop.innerHTML =
      '<div style="max-height:224px;overflow-y:auto" class="grid grid-cols-8 gap-0.5 p-2">' +
      EMOJIS.map((e) =>
        `<button type="button" class="text-lg leading-none w-9 h-9 flex items-center justify-center rounded-lg hover:bg-gray-100 transition" data-emoji="${e}">${e}</button>`
      ).join("") +
      "</div>";
  }

  // Above the anchor (right edge flush), clamped to the viewport;
  // not enough room above → below the anchor.
  function position(anchor) {
    const r = anchor.getBoundingClientRect();
    const w = pop.offsetWidth;
    const h = pop.offsetHeight;
    const left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
    let top = r.top - h - 6;
    if (top < 8) top = r.bottom + 6;
    top = Math.min(Math.max(8, top), window.innerHeight - h - 8);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
  }

  function open(anchor, onPick) {
    if (!anchor) return;
    const el = ensurePop();
    // Second click on the same button = close (toggle).
    if (!el.classList.contains("hidden") && state.anchor === anchor) {
      close();
      return;
    }
    state = { anchor, cb: onPick };
    renderGrid();
    el.classList.remove("hidden");
    position(anchor);
  }

  function close() {
    if (pop) pop.classList.add("hidden");
    state = { anchor: null, cb: null };
  }

  // Popover with grid preloaded (hidden): the Tailwind Play CDN
  // generates the grid classes only when they become visible in the DOM —
  // without warm-up the FIRST open would be briefly unstyled (measurement + look).
  // With "interactive" (script at end of body) directly, otherwise after DOM ready.
  function warmUp() {
    ensurePop();
    renderGrid();
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", warmUp);
  } else {
    warmUp();
  }

  window.EMOJIS_QUICK = QUICK;
  window.emojiPicker = { open };

  // Insert emoji at the cursor position of the textarea (replaces selection).
  window.insertEmojiAtCursor = function insertEmojiAtCursor(textarea, emoji) {
    if (!textarea) return;
    const start = textarea.selectionStart != null ? textarea.selectionStart : textarea.value.length;
    const end = textarea.selectionEnd != null ? textarea.selectionEnd : start;
    textarea.value = textarea.value.slice(0, start) + emoji + textarea.value.slice(end);
    const pos = start + emoji.length;
    textarea.setSelectionRange(pos, pos);
    textarea.focus();
    // "input" → autosize listener of the compose fields reacts.
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  };
})();
