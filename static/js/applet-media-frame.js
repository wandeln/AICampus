// Kamera/Mikrofon im Applet (Iframe-Seite) — wird serverseitig inline in
// jedes HTML-Applet injiziert (main.py, _APPLET_API_SCRIPT).
//
// Chrome erlaubt getUserMedia in sandboxed Iframes ohne allow-same-origin
// nicht ("Invalid security origin"). Daher: navigator.mediaDevices.getUserMedia
// wird hier ersetzt — die Host-Seite (markdown-renderer.js, Applet-Media-Host)
// öffnet Kamera/Mikrofon (nur bei deklariertem Meta-Tag aicampus-permissions) und
// schickt Video-Frames (ImageBitmap) und Audio-Samples per postMessage.
// Daraus entsteht hier wieder ein normaler MediaStream (Canvas-captureStream
// + AudioContext → MediaStreamDestination).
(function () {
  if (window.parent === window || window.__aicampusMedia) return;
  window.__aicampusMedia = true;
  var md = navigator.mediaDevices;
  if (!md) { md = {}; try { Object.defineProperty(navigator, "mediaDevices", { value: md }); } catch (e) { return; } }
  var seq = 0, sess = {};

  function send(m) { try { parent.postMessage(m, "*"); } catch (e) {} }

  md.getUserMedia = function (c) {
    c = c || {};
    if (!c.video && !c.audio) return Promise.reject(new TypeError("video oder audio angeben."));
    var id = ++seq;
    return new Promise(function (res, rej) {
      sess[id] = { res: res, rej: rej, video: !!c.video, audio: !!c.audio };
      send({ source: "aicampus-media-start", id: id,
             video: c.video ? JSON.parse(JSON.stringify(c.video)) : false,
             audio: c.audio ? JSON.parse(JSON.stringify(c.audio)) : false });
    });
  };

  function stop(id, kind) {
    var s = sess[id];
    if (!s) return;
    send({ source: "aicampus-media-stop", id: id, kind: kind || null });
    if (!kind || kind === "audio") {
      if (s.ac) s.ac.close().catch(function () {});
      s.ac = null;
    }
    if (!kind || kind === "video") s.canvas = null;
    if (!s.ac && !s.canvas) delete sess[id];
  }

  function wrapStop(t, id, kind) {
    var orig = t.stop.bind(t);
    t.stop = function () { orig(); stop(id, kind); };
  }

  function ready(s, id, d) {
    var tracks = [];
    if (d.video) {
      s.canvas = document.createElement("canvas");
      s.ctx = s.canvas.getContext("2d");
      var vt = s.canvas.captureStream().getVideoTracks()[0];
      wrapStop(vt, id, "video");
      tracks.push(vt);
    }
    if (d.rate) {
      var ac = s.ac = new AudioContext({ sampleRate: d.rate });
      s.q = []; s.off = 0;
      var node = ac.createScriptProcessor(2048, 1, 1);
      node.onaudioprocess = function (e) {
        var out = e.outputBuffer.getChannelData(0), i = 0;
        while (i < out.length && s.q.length) {
          var ch = s.q[0], n = Math.min(out.length - i, ch.length - s.off);
          out.set(ch.subarray(s.off, s.off + n), i);
          i += n; s.off += n;
          if (s.off >= ch.length) { s.q.shift(); s.off = 0; }
        }
        if (i < out.length) out.fill(0, i);
      };
      var dest = ac.createMediaStreamDestination();
      node.connect(dest);
      ac.resume().catch(function () {});
      var at = dest.stream.getAudioTracks()[0];
      wrapStop(at, id, "audio");
      tracks.push(at);
    }
    s.stream = new MediaStream(tracks);
    s.res(s.stream);
  }

  window.addEventListener("message", function (e) {
    var d = e.data;
    if (!d || e.source !== window.parent || typeof d.source !== "string") return;
    var s = sess[d.id];
    if (!s) return;
    if (d.source === "aicampus-media-frame") {
      var b = d.bitmap;
      if (s.canvas) {
        if (s.canvas.width !== b.width) s.canvas.width = b.width;
        if (s.canvas.height !== b.height) s.canvas.height = b.height;
        s.ctx.drawImage(b, 0, 0);
      }
      b.close();
      send({ source: "aicampus-media-ack", id: d.id });
    } else if (d.source === "aicampus-media-audio") {
      if (s.ac) {
        s.q.push(d.data);
        if (s.q.length > 16) s.q.splice(0, s.q.length - 8); // Latenz begrenzen
      }
    } else if (d.source === "aicampus-media-ready") {
      ready(s, d.id, d);
    } else if (d.source === "aicampus-media-error") {
      delete sess[d.id];
      var err;
      try { err = new DOMException(d.message || "Zugriff verweigert.", d.name || "NotAllowedError"); }
      catch (x) { err = new Error(d.message); }
      s.rej(err);
    } else if (d.source === "aicampus-media-ended") {
      if (s.stream) s.stream.getTracks().forEach(function (t) { t.stop(); });
    }
  });

  window.addEventListener("pagehide", function () {
    Object.keys(sess).forEach(function (id) { stop(Number(id)); });
  });
})();
