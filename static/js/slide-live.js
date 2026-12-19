// ─────────────────────────────────────────────────────────────────────
// Live notes (pen/whiteboard/laser) — connection + sync core.
//
// One WebSocket per deck (/ws/courses/{c}/slides/{d}/live), shared by
// tutor (sends + receives) and student (receive only). Singleton:
// survives Reveal remounts. See docs/LLM-plans/slide-annotations-live-share.md.
//
// Slide ↔ slide_uid mapping: the server delivers `slide_uids` (leaf slides
// in Reveal order); slides.js sets `data-slide-uid` on every <section>.
// L.setDeck() builds the uid ↔ (h,v) map from it. The wire protocol only knows uids.
//
// Events (L.on): open, close, status, share, live, presence, laser, remote-op, gap
// ─────────────────────────────────────────────────────────────────────
(function () {
  const L = (window.aicampusLive = {
    active: false,   // tutor: server sync active (plugin reports events) — plugin checks this
    tutor: false,
    shared: false,
    live: false,     // tutor: can be followed live by students/other lecturers (popup at start / key V)
    userKey: "0",
    presence: [],
    status: "ok",    // ok | offline
    cid: null,
  });

  let cfg = null;
  let ws = null;
  let retry = 0;
  const handlers = {};
  L.on = (t, fn) => {
    (handlers[t] = handlers[t] || []).push(fn);
    return () => { handlers[t] = handlers[t].filter((x) => x !== fn); };   // unsubscribe (remount)
  };
  const emit = (t, d) => (handlers[t] || []).forEach((fn) => {
    try { fn(d); } catch (e) { console.error("[slide-live]", t, e); }
  });

  // ── Slide ↔ uid ────────────────────────────────────────────────────
  const uidToHv = new Map();
  const hvToUid = new Map();
  const fragUids = new Set(); // slides with .fragment (Reveal: f=-1 instead of undefined without a visible fragment)
  L.setDeck = function (root) {
    uidToHv.clear();
    hvToUid.clear();
    fragUids.clear();
    let h = 0;
    for (const sec of root.children) {
      if (sec.tagName !== "SECTION") continue;
      const kids = [...sec.children].filter((c) => c.tagName === "SECTION");
      const reg = (el, v) => {
        const uid = el.getAttribute("data-slide-uid");
        if (!uid) return;
        uidToHv.set(uid, { h, v });
        if (el.querySelector(".fragment")) fragUids.add(uid);
        hvToUid.set(h + "," + v, uid);
      };
      if (kids.length) kids.forEach((k, v) => reg(k, h, v)); else reg(sec, 0);
      h++;
    }
  };
  L.uidFor = (h, v) => hvToUid.get(h + "," + (v || 0));
  L.hvFor = (uid) => uidToHv.get(uid);
  L.hasFrag = (uid) => fragUids.has(uid);

  // ── Config space ↔ pixels (laser): like the plugin geometry (min scale, centered) ──
  L.toCfg = (px, py, w, h) => {
    const sc = Math.min(w / cfg.slideW, h / cfg.slideH);
    return { x: (px - (w - cfg.slideW * sc) / 2) / sc, y: (py - (h - cfg.slideH * sc) / 2) / sc };
  };
  L.fromCfg = (x, y, w, h) => {
    const sc = Math.min(w / cfg.slideW, h / cfg.slideH);
    return { x: (w - cfg.slideW * sc) / 2 + x * sc, y: (h - cfg.slideH * sc) / 2 + y * sc };
  };

  // ── Connection ─────────────────────────────────────────────────────
  const cs = Math.random().toString(36).slice(2, 12);
  let seq = 0;
  const unacked = [];       // [{seq, msg, key}]
  const revs = new Map();   // "uid|mode|f" → rev
  const loaded = new Set(); // student: slides with loaded state
  const loading = new Map();// student: uid → ops buffered during the fetch
  let flushWaiters = [];

  const rowKey = (uid, mode, f) => uid + "|" + mode + "|" + (f == null ? -1 : f);
  L.rowKey = rowKey;
  L.revs = revs;

  function setStatus(s) {
    if (L.status === s) return;
    L.status = s;
    emit("status", s);
  }

  function rawSend(obj) {
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }

  L.init = function (c) {
    cfg = c;
    L.tutor = !!c.tutor;
    L.guest = !!c.guest;                 // guest with invite link
    L.userKey = String(c.userId);
    connect();
  };

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    try {
      ws = new WebSocket(`${proto}://${location.host}/ws/courses/${cfg.courseId}/slides/${cfg.deckId}/live${cfg.invited ? "?invited=1" : ""}`);
    } catch (e) {
      ws = null;
      return setTimeout(connect, 5000);
    }
    const mine = ws;
    mine.onopen = () => {
      retry = 0;
      setStatus("ok");
      for (const u of unacked) rawSend(u.msg); // resend unacknowledged ops (server deduplicates)
      if (L.tutor && L.live) rawSend({ type: "live", on: true });   // live status applies per connection
      emit("open");
    };
    mine.onmessage = (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch { return; }
      handle(m);
    };
    mine.onclose = (e) => {
      if (ws === mine) ws = null;
      setStatus("offline");
      emit("close");
      if (L.guest && (e.code === 4401 || e.code === 4403 || e.code === 4429)) {   // link invalid / deck full
        emit("revoked", e.code);
        return;
      }
      setTimeout(connect, Math.min(15000, 1000 * 2 ** retry++));
    };
  }

  function handle(m) {
    switch (m.type) {
      case "hello":
        L.cid = m.cid;
        L.shared = !!m.shared;
        emit("share", L.shared);
        break;
      case "ack": {
        const i = unacked.findIndex((u) => u.seq === m.seq);
        if (i >= 0) {
          const u = unacked.splice(i, 1)[0];
          if (m.rev != null && u.key) revs.set(u.key, Math.max(revs.get(u.key) || 0, m.rev));
          if (m.err) console.warn("[slide-live] Op vom Server abgelehnt", u.msg);
        }
        if (!unacked.length) checkFlushed();
        break;
      }
      case "op":
        incomingOp(m);
        break;
      case "presence":
        L.presence = m.tutors || [];
        emit("presence", L.presence);
        break;
      case "laser":
        emit("laser", m);
        break;
      case "share":
        L.shared = !!m.shared;
        emit("share", L.shared);
        break;
      case "content":
        emit("content", m);
        break;
      case "guests":
        L.guests = m.n || 0;
        emit("guests", L.guests);
        break;
    }
  }

  // ── Incoming ops (from other tutors) ───────────────────────────
  function incomingOp(m) {
    if (m.kind === "reset_all") {
      revs.clear();
      loaded.clear();
      emit("remote-op", m);
      return;
    }
    if (loading.has(m.slide)) { loading.get(m.slide).push(m); return; }
    if (!L.tutor && !loaded.has(m.slide)) return;   // student: only loaded slides
    const key = rowKey(m.slide, m.mode, m.f);
    const known = revs.get(key) || 0;
    if (m.rev <= known) return;                      // already seen
    if (m.rev !== known + 1) { emit("gap", { uid: m.slide }); return; }
    revs.set(key, m.rev);
    emit("remote-op", m);
  }

  // Student: load slide (buffer ops during the fetch, then apply by rev)
  L.beginLoad = (uid) => loading.set(uid, []);
  L.markLoaded = (uid, rows) => {
    for (const k of [...revs.keys()]) if (k.startsWith(uid + "|")) revs.delete(k);
    for (const r of rows) revs.set(rowKey(uid, r.mode, r.f), r.rev);
    loaded.add(uid);
    const buf = loading.get(uid) || [];
    loading.delete(uid);
    buf.forEach(incomingOp);
  };
  L.endLoad = (uid) => loading.delete(uid);
  L.unloadAll = () => { loaded.clear(); loading.clear(); revs.clear(); };

  // ── Outgoing ops (tutor) ─────────────────────────────────────────
  const pending = new Map(); // key → {uid, mode, f, events[]}
  let pendTimer = 0;

  function sendOp(msg, key) {
    msg.type = "op";
    msg.cs = cs;
    msg.seq = ++seq;
    unacked.push({ seq: msg.seq, msg, key });
    if (!rawSend(msg)) setStatus("offline");
  }

  function flushPending() {
    clearTimeout(pendTimer);
    pendTimer = 0;
    for (const p of pending.values()) {
      for (let i = 0; i < p.events.length; i += 400) {
        sendOp({ kind: "append", slide: p.uid, mode: p.mode, f: p.f, events: p.events.slice(i, i + 400) },
          rowKey(p.uid, p.mode, p.f));
      }
    }
    pending.clear();
  }

  // Plugin hooks (see plugin.js, AICAMPUS PATCH "Live notes")
  // Whiteboard (mode 1) is global: pseudo slide WB, f = page number (event.board)
  const WB = "_wb";
  L.WB = WB;
  L.onEvent = (mode, idx, ev) => {
    const uid = mode === 1 ? WB : L.uidFor(idx.h, idx.v);
    if (!uid) return;
    const f = mode === 1 ? (ev.board || 0) : (idx.f == null ? -1 : idx.f);
    const key = rowKey(uid, mode, f);
    let p = pending.get(key);
    if (!p) pending.set(key, (p = { uid, mode, f, events: [] }));
    p.events.push(ev);
    if (!pendTimer) pendTimer = setTimeout(flushPending, 120);
  };
  // Shared history (undo/redo per slide/whiteboard page): the server executes it
  // and sends the result as remove/append op to ALL lecturers (including the initiator).
  L.onHistory = (kind, mode, idx) => {   // kind: "undo" | "redo"; mode 1: idx.f = page number
    const uid = mode === 1 ? WB : L.uidFor(idx.h, idx.v);
    if (!uid) return;
    flushPending();
    const f = mode === 1 ? (idx.f || 0) : (idx.f == null ? -1 : idx.f);
    sendOp({ kind, slide: uid, mode, f }, null);
  };
  L.onResetAll = () => {
    flushPending();
    sendOp({ kind: "reset_all" }, null);
    revs.clear();
  };

  function checkFlushed() {
    if (pending.size || unacked.length) return;
    flushWaiters.forEach((r) => r());
    flushWaiters = [];
  }
  /** Waits (max. 2.5 s) until everything is sent + acknowledged (before remount/reload). */
  L.flush = () => new Promise((res) => {
    flushPending();
    if (!unacked.length) return res();
    flushWaiters.push(res);
    setTimeout(res, 2500);
  });
  window.addEventListener("pagehide", flushPending);

  // ── Presence / Laser / Live (Tutor) ────────────────────────────
  let lastView = "";
  L.sendView = (v) => {
    if (!L.tutor) return;
    const uid = L.uidFor(v.h, v.v);
    if (!uid) return;
    const msg = { type: "view", slide: uid, f: v.f == null ? -1 : v.f, mode: v.mode, board: v.board || 0, active: v.active };
    const s = JSON.stringify(msg);
    if (s === lastView) return;
    lastView = s;
    rawSend(msg);
  };
  L.resendView = () => { lastView = ""; };

  // Laser: all mouse points are collected and sent ~20×/s as a packet
  // (`pts`, config space) → the viewer plays them back evenly (smooth
  // line instead of 25 Hz corners). State changes (pressed/off) send the
  // packet immediately so that order and end point are correct.
  const LASER_BATCH_MS = 50;
  let laserBuf = [], laserTimer = 0, laserState = null; // laserState: {slide, pressed}
  function flushLaser() {
    clearTimeout(laserTimer);
    laserTimer = 0;
    if (!laserBuf.length || !laserState) return;
    const last = laserBuf[laserBuf.length - 1];
    rawSend({ type: "laser", slide: laserState.slide, on: true, pressed: laserState.pressed, x: last[0], y: last[1], pts: laserBuf });
    laserBuf = [];
  }
  L.sendLaser = (px, py, pressed, on, w, h, idx) => {
    if (!L.tutor || !ws) return;
    const uid = L.uidFor(idx.h, idx.v);
    if (!uid) return;
    pressed = !!pressed;
    if (laserState && (laserState.slide !== uid || laserState.pressed !== pressed || !on)) flushLaser();
    if (!on) {
      laserState = null;
      rawSend({ type: "laser", slide: uid, on: false, pressed: false });
      return;
    }
    laserState = { slide: uid, pressed };
    const q = L.toCfg(px, py, w, h);
    laserBuf.push([Math.round(q.x * 10) / 10, Math.round(q.y * 10) / 10]);
    if (laserBuf.length >= 40) flushLaser();
    else if (!laserTimer) laserTimer = setTimeout(flushLaser, LASER_BATCH_MS);
  };

  L.setLive = (on) => {
    L.live = !!on;
    rawSend({ type: "live", on: L.live });
    emit("live", L.live);
  };

  // ── Tutor: seed server state → plugin storage (sessionStorage) ────
  // The plugin loads `config.storage` synchronously at init; we write the
  // canonical server state with the CURRENT indices (h,v) into it beforehand →
  // notes move with their slides, also after remounts.
  L.seedTutor = async function (storageKey) {
    try {
      await L.flush();
      const r = await fetch(`/api/courses/${cfg.courseId}/slides/${cfg.deckId}/annotations`, { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status);
      const d = await r.json();
      L.shared = !!d.shared;
      emit("share", L.shared);
      const storage = [0, 1].map(() => ({ width: cfg.slideW, height: cfg.slideH, data: [] }));
      revs.clear();
      for (const row of d.rows) {
        revs.set(rowKey(row.uid, row.mode, row.f), row.rev);
        if (row.uid === WB) {            // global whiteboard: all pages into ONE entry
          if (!row.events.length) continue;
          let d = storage[1].data.find((x) => x.slide.h === 0 && x.slide.v === 0);
          if (!d) storage[1].data.push((d = { slide: { h: 0, v: 0 }, events: [], duration: 0 }));
          for (const e of row.events) d.events.push(Object.assign({ board: row.f }, e, { time: d.events.length }));
          d.duration = d.events.length;
          continue;
        }
        const hv = L.hvFor(row.uid);
        if (!hv || !row.events.length) continue;
        const slide = { h: hv.h, v: hv.v };
        if (row.f >= 0 || (row.f === -1 && L.hasFrag(row.uid))) slide.f = row.f;
        storage[row.mode].data.push({
          slide,
          events: row.events.map((e, i) => Object.assign({}, e, { time: i })),
          duration: row.events.length,
        });
      }
      sessionStorage.setItem(storageKey, JSON.stringify(storage));
      L.active = true;
    } catch (e) {
      console.warn("[slide-live] Notizen nicht vom Server geladen — nur lokal:", e);
      L.active = false;
      setStatus("offline");
    }
  };

  /** Tutor: fetch rows of a slide from the server (gap/reconnect) → list {uid,mode,f,rev,events}. */
  L.fetchRows = async (uid) => {
    const url = uid
      ? `/api/courses/${cfg.courseId}/slides/${cfg.deckId}/annotations/slide?uid=${encodeURIComponent(uid)}`
      : `/api/courses/${cfg.courseId}/slides/${cfg.deckId}/annotations`;
    const r = await fetch(url, { credentials: "same-origin" });
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    return d.rows.map((x) => Object.assign({ uid }, x));
  };
})();
