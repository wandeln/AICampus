// CodeMirror 6 shim — provides window.CodeMirror (the CM5-compatible facade
// used by all templates) immediately.
//
// The templates initialize editors from classic inline scripts via
// CodeMirror.fromTextArea(...). The CM6 core is only available after the
// ES module (codemirror6-setup.js, deferred) has loaded. Therefore:
//
//  - As long as the module is not yet loaded, fromTextArea() creates a
//    lightweight placeholder: the original textarea is moved into a wrapper
//    <div> and stays editable — the page remains fully
//    functional even if the CDN module never arrives (offline).
//  - When the module loads, all placeholders are upgraded in place: the
//    real CM6Editor takes over (DOM stays at the same spot), the
//    registered handlers are transferred. Template closures keep
//    holding the placeholder reference and thus work unchanged.
//  - Editors created AFTER the module load (e.g. script
//    sections dynamically on click) get the real
//    CM6Editor directly.
(function () {
  "use strict";
  if (window.CodeMirror) return;

  const pending = []; // placeholders waiting for the upgrade

  // ── Helpers: CM5 0-based {line, ch} ⇄ character index ──────────────
  function lineOf(str, idx) {
    let n = 0, i = 0;
    while (i < idx && i < str.length) { if (str.charCodeAt(i) === 10) n++; i++; }
    return n;
  }
  function posIndex(str, line, ch) {
    let idx = 0, n = 0;
    while (n < line && idx < str.length) {
      if (str.charCodeAt(idx) === 10) n++;
      idx++;
    }
    const lineStart = str.lastIndexOf("\n", idx - 1) + 1;
    return Math.min(str.length, lineStart + Math.max(0, ch));
  }

  // ── Placeholder (fallback + pre-upgrade) ───────────────────────────
  class Placeholder {
    constructor(ta, cfg) {
      this.ta = ta;
      this.cfg = cfg || {};
      this._impl = null;
      this._handlers = { change: [] };
      const self = this;
      this._inputHandler = () => self._fireChange();
      ta.addEventListener("input", this._inputHandler);
      if (this.cfg.readOnly) ta.readOnly = true;
      const wrapper = document.createElement("div");
      wrapper.className = "ta-cm ta-cm-fallback";
      ta.parentNode.insertBefore(wrapper, ta);
      wrapper.appendChild(ta);
      this.wrapper = wrapper;
    }

    _fireChange() {
      for (const fn of this._handlers.change.slice()) {
        try { fn(this); } catch (err) { console.error(err); }
      }
    }

    getValue() { return this._impl ? this._impl.getValue() : this.ta.value; }

    setValue(v) {
      if (this._impl) return this._impl.setValue(v);
      v = String(v == null ? "" : v);
      if (this.ta.value === v) return; // CM5 behavior: no change event for an identical value
      this.ta.value = v;
      this._fireChange();
    }

    setInitialContent(v) {
      if (this._impl) return this._impl.setInitialContent(v);
      this.setValue(v);
    }

    getCursor() {
      if (this._impl) return this._impl.getCursor();
      const s = this.ta.selectionStart == null ? 0 : this.ta.selectionStart;
      return { line: lineOf(this.ta.value, s), ch: s - (this.ta.value.lastIndexOf("\n", s - 1) + 1) };
    }

    setCursor(line, ch, opts) {
      if (this._impl) return this._impl.setCursor(line, ch, opts);
      const idx = posIndex(this.ta.value, line, ch);
      try { this.ta.setSelectionRange(idx, idx); } catch (err) { /* ignore */ }
      if (!opts || opts.scroll !== false) this.ta.focus();
    }

    replaceRange(text, from, to) {
      if (this._impl) return this._impl.replaceRange(text, from, to);
      const v = this.ta.value;
      const a = posIndex(v, from.line, from.ch);
      const b = to ? posIndex(v, to.line, to.ch) : a;
      const t = String(text == null ? "" : text);
      this.ta.value = v.slice(0, a) + t + v.slice(b);
      this._fireChange();
    }

    indexFromPos(pos) {
      return this._impl ? this._impl.indexFromPos(pos) : posIndex(this.ta.value, pos.line, pos.ch);
    }

    lastLine() {
      return this._impl ? this._impl.lastLine() : lineOf(this.ta.value, this.ta.value.length);
    }

    on(type, fn) {
      if (this._impl) return this._impl.on(type, fn);
      if (type === "change") this._handlers.change.push(fn);
      return this;
    }

    off(type, fn) {
      if (this._impl) return this._impl.off(type, fn);
      if (type === "change") {
        const i = this._handlers.change.indexOf(fn);
        if (i >= 0) this._handlers.change.splice(i, 1);
      }
      return this;
    }

    focus() { return this._impl ? this._impl.focus() : this.ta.focus(); }
    refresh() { if (this._impl) this._impl.refresh(); } // CM6: no-op (ResizeObserver)

    getOption(name) {
      if (this._impl) return this._impl.getOption(name);
      if (name === "readOnly") return this.ta.readOnly ? "nocursor" : false;
      return this.cfg[name];
    }

    setOption(name, value) {
      if (this._impl) return this._impl.setOption(name, value);
      if (name === "readOnly") this.ta.readOnly = !!value;
    }

    getWrapperElement() { return this._impl ? this._impl.getWrapperElement() : this.wrapper; }
    getScrollerElement() { return this._impl ? this._impl.getScrollerElement() : this.ta; }
    save() { if (this._impl) this._impl.save(); } // placeholder: ta is always in sync

    toTextArea() {
      if (this._impl) return this._impl.toTextArea();
      this.wrapper.replaceWith(this.ta);
    }

    scrollToLineTop(line) {
      if (this._impl) return this._impl.scrollToLineTop(line);
      const idx = posIndex(this.ta.value, line, 0);
      this.ta.focus();
      try { this.ta.setSelectionRange(idx, idx); } catch (err) { /* ignore */ }
    }

    // One-time upgrade to the real CM6Editor (called by __connect).
    _upgrade(EditorClass) {
      if (!this.wrapper.isConnected || !this.wrapper.contains(this.ta) || !this.ta.isConnected) return null;
      const impl = new EditorClass(this.ta, this.cfg, this.wrapper);
      impl._handlers = this._handlers; // transfer registered listeners
      // Take over the cursor from the fallback phase: a slide jump
      // (scrollToLineTop) may have been applied in the placeholder textarea
      // before the CM6 module loaded — otherwise the upgrade
      // (fresh state, cursor/scroll at top) would discard the jump. On
      // mobile networks the CM6 module (CDN) is often slower than the local
      // content fetch → exactly this race.
      const sel = this.ta.selectionStart;
      if (sel != null && sel > 0) {
        try { impl.scrollToLineTop(lineOf(this.ta.value, sel)); } catch (err) { /* ignore */ }
      }
      this.ta.removeEventListener("input", this._inputHandler);
      this.wrapper.classList.remove("ta-cm-fallback");
      this._impl = impl;
      return impl;
    }
  }

  // ── Public API (CM5-compatible subset) ──────────────────────────────
  const CodeMirror = {
    __cm6Ready: false,
    __CM6EditorClass: null,
    // Mode registration — templates check availability here
    // (workspace.js cmModeForPath, markdown-renderer.js, slides_edit.html).
    modes: {
      python: true, javascript: true, htmlmixed: true, xml: true,
      markdown: true, gfm: true, "aicampus-markdown": true,
      clike: true, shell: true, yaml: true,
    },
    mimeModes: {
      "text/css": true, "application/json": true,
      "text/x-csrc": true, "text/x-c++src": true,
      "text/x-nasm": true, "text/x-nginx-conf": true, "text/x-sql": true,
      "text/x-ini": true, "text/x-toml": true, "text/plain": true,
    },

    fromTextArea(ta, cfg) {
      if (CodeMirror.__cm6Ready) return new CodeMirror.__CM6EditorClass(ta, cfg);
      const ph = new Placeholder(ta, cfg);
      pending.push(ph);
      return ph;
    },

    // Called by codemirror6-setup.js as soon as the CM6 core is loaded.
    __connect(EditorClass) {
      CodeMirror.__CM6EditorClass = EditorClass;
      CodeMirror.__cm6Ready = true;
      for (const ph of pending.slice()) ph._upgrade(EditorClass);
      pending.length = 0;
    },
  };

  window.CodeMirror = CodeMirror;
})();
