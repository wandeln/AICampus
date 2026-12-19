// ─── Motivations-Popup (Gamification) ─────────────────────────────────
// Badge-Popup + Partikel-Effekte nach einer Einreichung. Genutzt von der
// Aufgabenseite (task_solve_base.html) und den Inline-Widgets
// (@task_mc: task-mc.js, @task_applet: task-applet.js).
//   AICampusMotivation.show({points, maxPoints, feedback, actions, animate})
//     feedback: Markdown (optional) → Button „Feedback“ wechselt zur Feedback-Ansicht
//     actions: [{label, primary, href, onClick}] (Default: „Schließen“)
//     animate: false → ohne Partikel (z. B. Feedback erneut öffnen)
//   AICampusMotivation.show({emoji, message, sub, actions}) — freier Inhalt
//   AICampusMotivation.tier(pct) → {key, emoji, badge, animation}
(function () {
  const MESSAGES = {
    below50: [
      _("You'll do better next time! 💪"),
      _("Practice makes perfect — nobody starts as a master"),
      _("Practice makes perfect! ✨"),
      _("Don't give up – you can do it!"),
      _("Every attempt takes you a step further! 🚀"),
      _("Keep going – the effort pays off!"),
    ],
    "50to70": [
      _("Yeah, done! But there's room for more! 🎯"),
      _("Phew, at least you passed! 🙌"),
      _("Good start – with practice it'll be perfect!"),
      _("Passed! A little more and you're at the top! ⭐"),
      _("Solid result – you're on the right track! 📈"),
    ],
    "70to80": [_("Congratulations! Bronze earned!"), _("Well done! Bronze won!"), _("Great job – bronze secured!")],
    "80to90": [_("Super! Silver earned!"), _("Excellent! You're a pro!"), _("Bravo! A silver performance!")],
    "90to99": [_("Brilliant! Gold earned!"), _("Outstanding! You rock!"), _("Fantastic! A golden performance!"), _("Exceptional! Almost perfect!")],
    "100": [
      _("Absolute perfection! 💎 Masterful!"),
      _("Platinum! You're unbeatable! 💎"),
      _("Perfect! A true master! 💎"),
      _("Bull's-eye! Legendary performance! 💎"),
      _("100% – You dominated it! 💎"),
    ],
  };

  function tier(pct) {
    if (pct < 50) return { key: "below50", emoji: "💪", badge: null, animation: "none" };
    if (pct < 70) return { key: "50to70", emoji: "🎯", badge: null, animation: "none" };
    if (pct < 80) return { key: "70to80", emoji: "🥉", badge: "badge-bronze", animation: "confetti" };
    if (pct < 90) return { key: "80to90", emoji: "🥈", badge: "badge-silver", animation: "fireworks-small" };
    if (pct < 100) return { key: "90to99", emoji: "🥇", badge: "badge-gold", animation: "fireworks-big" };
    return { key: "100", emoji: "💎", badge: "badge-platinum", animation: "gold-rain" };
  }
  const pick = (key) => MESSAGES[key][Math.floor(Math.random() * MESSAGES[key].length)];

  // Overlay + Canvas einmalig; im Vollbild (Folien) ins Vollbild-Element hängen
  let overlay, canvas;
  function ensureDom() {
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.className = "badge-overlay";
      overlay.innerHTML =
        '<div class="badge-modal"><span class="badge-emoji"></span>' +
        '<div class="badge-message"></div><div class="badge-sub"></div><div class="badge-tier-wrap"></div>' +
        '<div class="badge-feedback markdown-feedback"></div><div class="badge-actions"></div></div>';
      overlay.addEventListener("click", (e) => { if (e.target === overlay) hide(); });
      // Tasten nicht an reveal.js etc. durchreichen; Esc schließt
      overlay.addEventListener("keydown", (e) => { e.stopPropagation(); if (e.key === "Escape") hide(); });
      canvas = document.createElement("canvas");
      canvas.className = "motivation-canvas";
    }
    const host = document.fullscreenElement || document.body;
    if (overlay.parentElement !== host) host.append(overlay, canvas);
  }
  function hide() { overlay && overlay.classList.remove("active"); }

  function show(o) {
    // Maximiertes Applet (Popover/Top-Layer) würde das Popup verdecken → zurück
    try {
      document.querySelectorAll("iframe:popover-open").forEach((f) =>
        typeof setAppletExpanded === "function" && setAppletExpanded(f, false));
    } catch (e) { /* :popover-open unbekannt */ }
    ensureDom();
    const q = (s) => overlay.querySelector(s);
    let t = null;
    if (o.message) {
      q(".badge-emoji").textContent = o.emoji || "✅";
      q(".badge-message").textContent = o.message;
      q(".badge-sub").textContent = o.sub || "";
      q(".badge-tier-wrap").innerHTML = "";
    } else if (!o.maxPoints) {  // 0-Punkte-Aufgabe (z. B. Warmup): Prozent sinnlos
      q(".badge-emoji").textContent = "✅";
      q(".badge-message").textContent = _("Task submitted!");
      q(".badge-sub").textContent = _("This task gives no points.");
      q(".badge-tier-wrap").innerHTML = "";
    } else {
      const pct = (o.points / o.maxPoints) * 100;
      t = tier(pct);
      q(".badge-emoji").textContent = t.emoji;
      q(".badge-message").textContent = pick(t.key);
      const name = t.badge ? t.badge.slice(6, 7).toUpperCase() + t.badge.slice(7) : "";
      q(".badge-sub").textContent = _("{n} / {m} points", { n: o.points, m: o.maxPoints }) + ` · ${Math.round(pct)} %` + (name ? " · " + _("{name} badge", { name }) : "");
      q(".badge-tier-wrap").innerHTML = t.badge
        ? `<span class="badge-tier ${t.badge}">${t.emoji} ${name.toUpperCase()}</span>` : "";
      if (t.badge && o.animate !== false) animate(t.animation);
    }
    // Feedback: eigene Ansicht im Popup (Button „Feedback“ ↔ „Zurück“), damit es nicht zu hoch wird
    const fb = q(".badge-feedback");
    fb.textContent = o.feedback || "";
    if (o.feedback && typeof renderMarkdown === "function") renderMarkdown(o.feedback, fb).catch(() => {});
    const modal = q(".badge-modal");
    const acts = q(".badge-actions");
    const setActions = (list) => {
      acts.replaceChildren();
      for (const a of list) {
        const b = document.createElement(a.href ? "a" : "button");
        b.className = "badge-action-btn" + (a.primary ? " badge-action-primary" : "");
        b.textContent = a.label;
        if (a.href) b.href = a.href; else b.type = "button";
        b.addEventListener("click", () => { if (!a.keep) hide(); if (a.onClick) a.onClick(); });
        acts.appendChild(b);
      }
      (acts.querySelector(".badge-action-primary") || acts.firstChild)?.focus({ preventScroll: true });
    };
    const main = o.actions || [{ label: _("Close"), primary: true }];
    const summary = () => {
      modal.classList.remove("badge-fb-view");
      setActions(o.feedback ? [{ label: "📋 Feedback", keep: true, onClick: details }, ...main] : main);
    };
    const details = () => {
      modal.classList.add("badge-fb-view");
      setActions([{ label: "← " + _("Back"), keep: true, onClick: summary }, { label: _("Close"), primary: true }]);
    };
    summary();
    // Emoji-Animation bei jedem Öffnen neu abspielen
    const em = q(".badge-emoji");
    em.style.animation = "none"; void em.offsetHeight; em.style.animation = "";
    overlay.classList.add("active");
    return t;
  }

  // ─── Partikel-Effekte (Canvas) ───────────────────────────────
  let frame = null;
  function animate(type) {
    if (!canvas || type === "none") return;
    const ctx = canvas.getContext("2d");
    canvas.width = window.innerWidth;
    canvas.height = window.innerHeight;
    if (frame) cancelAnimationFrame(frame);
    let particles = [];
    const start = performance.now();
    const DURATION = type === "gold-rain" ? 5000 : type === "fireworks-big" ? 3500 : 3000;
    const gold = () => ["#ffd700", "#ffec80", "#daa520", "#f5c842"][Math.floor(Math.random() * 4)];

    function firework(pos, big) {
      const count = big ? 80 : 45;
      const colors = big ? ["#f87171", "#fbbf24", "#34d399", "#60a5fa", "#a78bfa", "#f472b6", "#ffffff"] : ["#60a5fa", "#93c5fd", "#bfdbfe", "#ffffff"];
      for (let i = 0; i < count; i++) {
        const angle = (Math.PI * 2 / count) * i;
        const speed = big ? 2 + Math.random() * 3 : 1.5 + Math.random() * 2;
        particles.push({
          x: pos.x, y: pos.y, vx: Math.cos(angle) * speed, vy: Math.sin(angle) * speed,
          size: big ? 2 + Math.random() * 1.5 : 1.7 + Math.random() * 1.2,
          color: colors[Math.floor(Math.random() * colors.length)],
          life: big ? 60 + Math.floor(Math.random() * 30) : 50 + Math.floor(Math.random() * 25),
          maxLife: big ? 90 : 60,
        });
      }
    }

    if (type === "confetti") {
      for (let i = 0; i < 80; i++) {
        particles.push({
          x: Math.random() * canvas.width, y: Math.random() * canvas.height * -0.5,
          w: 6 + Math.random() * 6, h: 4 + Math.random() * 4,
          color: ["#f87171", "#fbbf24", "#34d399", "#60a5fa", "#a78bfa", "#f472b6"][Math.floor(Math.random() * 6)],
          vx: (Math.random() - 0.5) * 2, vy: 1.5 + Math.random() * 2.5,
          rot: Math.random() * 360, rotSpeed: (Math.random() - 0.5) * 8,
        });
      }
    } else if (type === "fireworks-small" || type === "fireworks-big") {
      const big = type === "fireworks-big";
      for (let f = 0; f < (big ? 8 : 6); f++) {
        setTimeout(() => firework({
          x: canvas.width * (big ? 0.2 + Math.random() * 0.6 : 0.3 + Math.random() * 0.4),
          y: canvas.height * (big ? 0.1 + Math.random() * 0.4 : 0.2 + Math.random() * 0.3),
        }, big), f * (big ? 350 : 400));
      }
    } else if (type === "gold-rain") {
      for (let i = 0; i < 450; i++) {
        particles.push({
          x: Math.random() * canvas.width, y: Math.random() * canvas.height * -0.5,
          size: 2 + Math.random() * 4, color: gold(),
          vy: 2 + Math.random() * 4, vx: (Math.random() - 0.5), twinkle: Math.random() * Math.PI * 2,
        });
      }
    }

    function step(now) {
      const elapsed = now - start;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (elapsed > DURATION && particles.length === 0) { frame = null; return; }
      const fade = elapsed > DURATION - 500 ? Math.max(0, 1 - (elapsed - (DURATION - 500)) / 500) : 1;
      particles.forEach((p) => {
        if (type === "confetti") {
          p.x += p.vx; p.y += p.vy; p.rot += p.rotSpeed;
          ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.rot * Math.PI / 180);
          ctx.globalAlpha = fade; ctx.fillStyle = p.color;
          ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h); ctx.restore();
        } else if (p.life !== undefined) {
          p.x += p.vx; p.y += p.vy; p.vy += 0.03; p.life -= 1;
          if (p.life > 0) {
            ctx.globalAlpha = (p.life / p.maxLife) * fade;
            ctx.beginPath(); ctx.arc(p.x, p.y, p.size, 0, Math.PI * 2); ctx.fillStyle = p.color; ctx.fill();
          }
        } else {
          p.y += p.vy; p.x += p.vx; p.twinkle += 0.1;
          const alpha = (0.5 + 0.5 * Math.sin(p.twinkle)) * fade;
          ctx.globalAlpha = alpha; ctx.beginPath(); ctx.arc(p.x, p.y, p.size, 0, Math.PI * 2); ctx.fillStyle = p.color; ctx.fill();
          ctx.globalAlpha = alpha * 0.3; ctx.beginPath(); ctx.arc(p.x, p.y - p.size * 2, p.size * 0.5, 0, Math.PI * 2); ctx.fill();
        }
      });
      ctx.globalAlpha = 1;
      particles = particles.filter((p) =>
        type === "confetti" ? p.y < canvas.height + 50 : p.life !== undefined ? p.life > 0 : p.y < canvas.height + 20);
      if (type === "gold-rain" && elapsed < DURATION && Math.random() < 0.3) {
        particles.push({
          x: Math.random() * canvas.width, y: -10, size: 2 + Math.random() * 4, color: gold(),
          vy: 2 + Math.random() * 4, vx: (Math.random() - 0.5), twinkle: Math.random() * Math.PI * 2,
        });
      }
      frame = requestAnimationFrame(step);
    }
    frame = requestAnimationFrame(step);
  }

  window.AICampusMotivation = { show, hide, tier };
})();
