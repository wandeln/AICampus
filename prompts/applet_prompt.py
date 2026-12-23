"""
Prompt template for the LLM-assisted generation/modification of interactive
HTML applets (e.g. visualizations, simulations, interactive plots)
or simple, non-interactive sketches/figures (e.g. static SVG).

The LLM creates a self-contained HTML file (vanilla JS + canvas/SVG,
optionally the locally mirrored libs Chart.js / Plotly / Three.js / KaTeX)
and answers as a JSON object with a subset of the requested
keys ("media" OR "media_edits", "title", "description") — omitted
keys = the field stays unchanged. ("media_edits" = local
replace_span edits on the existing HTML, applied server-side — analogous
to "content_edits" in the script.)

Optionally a reference image (medium from the course media library or
uploaded/drawn) is passed as a multimodal attachment — the LLM uses
it as a basis (conversion into an applet or faithful reproduction).

The applets run in a sandboxed iframe (allow-scripts, without
allow-same-origin) → the rules for this (no modules, no storage, no
external resources) are part of the prompt.
"""

# Task mode (applet tasks) — shared by local LLM and MCP
# (api/mcp_server.py: APPLET_MANUAL). Counterpart: window.AICampus (main.py).
APPLET_MEDIAPIPE_DOC = """\
MEDIAPIPE (only if the applet needs ready-made neural networks for images/camera: faces, hands, body pose, objects, segmentation, classification) — runs locally in the browser, use exactly these paths:
- <script src="/static/vendor/mediapipe/vision_bundle.js"></script> → global variable Vision.
- const files = { wasmLoaderPath: "/static/vendor/mediapipe/wasm/vision_wasm_internal.js", wasmBinaryPath: "/static/vendor/mediapipe/wasm/vision_wasm_internal.wasm" };
  const task = await Vision.FaceLandmarker.createFromOptions(files, { baseOptions: { modelAssetPath: "/static/vendor/mediapipe/models/face_landmarker.task", delegate: "GPU" }, runningMode: "VIDEO", numFaces: 1 });
  Per animation frame, only once video.readyState >= 2: const r = task.detectForVideo(video, performance.now()) (strictly increasing timestamps). For single images: runningMode "IMAGE" and task.detect(canvas).
- Available (ONLY these models, folder /static/vendor/mediapipe/models/):
  - FaceLandmarker: face_landmarker.task → r.faceLandmarks[i] (478 points), with outputFaceBlendshapes: true also r.faceBlendshapes[i].categories (expressions)
  - FaceDetector: blaze_face_short_range.tflite → r.detections[i].boundingBox (fast, box only)
  - GestureRecognizer: gesture_recognizer.task → recognizeForVideo()/recognize(); r.landmarks[i] (21 hand points), r.gestures[i][0].categoryName (Thumb_Up, Victory, Open_Palm, …). Use it for hand tracking as well (there is no hand_landmarker file).
  - PoseLandmarker: pose_landmarker_lite.task → r.landmarks[i] (33 points)
  - ObjectDetector: efficientdet_lite0.tflite → r.detections[i] {boundingBox (pixels), categories[0].categoryName/score}; ALWAYS set scoreThreshold: 0.5 (COCO classes)
  - ImageSegmenter: selfie_segmenter.tflite with outputCategoryMask: true → segmentForVideo()/segment(); r.categoryMask (person/background); call r.close() afterwards
  - ImageClassifier: efficientnet_lite0.tflite, ONLY with delegate: "CPU" → classifyForVideo()/classify(); r.classifications[0].categories (ImageNet)
- Landmark coordinates are normalized (0…1) → multiply by width/height. Drawing: own canvas code or new Vision.DrawingUtils(ctx).
- Loading takes a few seconds (about 14 MB plus the model): load ONLY after the click on the start button, show a loading indicator, display errors. The preview tile shows a static sketch.
- Input: the camera (see camera/microphone) or files chosen by the user via <input type="file">. Course images (/media/…) do NOT work (blocked by the browser: tainted canvas).
"""

APPLET_TASK_MODE_DOC = """\
TASK MODE (only if the applet is meant as a graded exercise, e.g. simulator/game with points — "applet task"):
- The applet grades itself and submits via window.AICampus: AICampus.submit({points, feedback}) → Promise with {points, maxPoints, attemptsLeft, mode} (error → reject with a message, e.g. deadline/no attempts left — display it).
  - points: achieved points, 0 … task.maxPoints (the applet converts itself, e.g. fraction × maxPoints, and rounds sensibly, e.g. to 0.5).
  - feedback: short, concrete feedback text (Markdown/KaTeX allowed): what went well, what did not, how to improve.
  - With the submission, the state last saved via AICampus.saveState is stored automatically → BEFORE submit, save the complete final state, incl. the applet's own result/feedback display (points, correct/wrong), so that the submission can later be restored from it.
- Self-explanatory: the applet itself shows goal, operation and grading criteria briefly and clearly (e.g. a concise instruction at the top, hints inside the applet) — the task description of the applet task stays as SHORT as possible (1–3 sentences) and just refers to the applet.
- The applet decides itself WHEN to submit (e.g. a "Submit" button or automatically at the end of a level). Every submission counts as an attempt — never submit in loops/continuously.
- AICampus.onTask(task => …) is called as soon as the applet runs as a task: task = {mode, maxPoints, attemptsLeft (null = unlimited)}. mode:
  - "solve": work on it normally and submit.
  - "practice": operable, but submitting is not (or no longer) possible (deadline/no attempts) — show a notice, no submit button.
  - "review": view of an earlier submission — AICampus.loadState() returns the state at submission time: show the result with feedback (correct/wrong, points) from it, lock the controls, do NOT submit.
  After submit, the response returns the new mode (e.g. "practice" after the last attempt). One working state per task: after a submission, the applet decides whether it resets for a new attempt (e.g. a "New attempt" button → AICampus.saveState(null) + restart).
- Without a task (embedded in script/slides) onTask is never called, AICampus.task stays null and AICampus.submit does nothing: the applet then works as a free exercise. Therefore ALWAYS also show result + feedback inside the applet itself; only show a submit button if AICampus.task is set.
- Parameters/levels: AICampus.params contains the hash parameters of the applet URL (…/applet.html#level=2 → AICampus.params.level === "2"); sensible defaults without parameters. This way one applet serves several tasks/levels. List supported parameters (name, values, default) in the applet description — the task chooses its parameters from them.
- The applet generates random variants itself (e.g. Math.random at startup)."""

# Technical/design rules + task mode — shared by the Applet Studio
# (APPLET_PROMPT_TEMPLATE) and applet tasks (prompts/applet_task_prompt.py).
APPLET_RULES = """\
The applet is embedded in a sandboxed iframe (<iframe
sandbox="allow-scripts">, without allow-same-origin) and loaded as a classic
script (no ES modules). THEREFORE adhere STRICTLY to these rules:

HTML structure:
- Deliver a COMPLETE HTML document: <!DOCTYPE html> … </html>, with ALL CSS in a <style> block in the <head> and ALL JS in <script> blocks in the <body>.
- The following libraries are available LOCALLY (NO CDN — use exactly these tags):
  - Chart.js (global variable Chart): <script src="/static/vendor/chart.umd.js"></script>
  - Plotly (global variable Plotly) for more complex/interactive charts (zoom, heatmaps, 3D): <script src="/static/vendor/plotly.min.js"></script>
  - Three.js (global variable THREE) incl. orbit controls (THREE.OrbitControls): <script src="/static/vendor/three.min.js"></script> AND <script src="/static/vendor/three.OrbitControls.js"></script>
  - KaTeX (global variable katex) for mathematical formulas: <link rel="stylesheet" href="/static/vendor/katex/katex.min.css"></link> AND <script src="/static/vendor/katex/katex.min.js"></script> (Attention: note the subfolder /katex/ in the path for both the CSS and the JS file!)
  - MediaPipe (face/hand/pose/object recognition): see MEDIAPIPE below
- Use EXCLUSIVELY these libraries plus vanilla JS, canvas, SVG and CSS. NO other external resources (the platform blocks all requests to other servers): no further CDN links, no fetch/XHR, no images from URLs, no ES modules (no type="module"), no import maps. With Plotly: no "mapbox"/"map" traces (MapLibre needs web workers, which are not available in the sandbox).
- NO access to localStorage, sessionStorage or cookies (not available in the sandbox). Keep state in JavaScript variables; if it should persist until the next opening (inputs, progress, settings), save it per user via the injected API: AICampus.loadState() → Promise (state or null; await it at startup, then initialize) and AICampus.saveState(state) (JSON-serializable, ≤ 200 KB; call on changes, saving is batched). Handle unknown/older states tolerantly (do not crash, start with defaults if necessary).
- Mathematical formulas: use KaTeX (same library the course platform uses for LaTeX), e.g. katex.renderToString("H(X) = -\\\\sum_i p_i \\\\log_2 p_i", { throwOnError: false, displayMode: true }) inserted into an element — never display raw LaTeX source.

Design:
- SPACE-SAVING (applets are embedded without a frame and with a transparent background in scripts/slides - so elements in the applet may need their own background and boundary):
  - NO card/frame blocks with large padding around the content; minimal padding on the root element (≤ 8 px, ideally 0).
  - The main visualization window (canvas/SVG/chart/3D) should extend as close as possible to the edges of the applet window.
  - Place controls sparingly: as a compact overlay on top of the visualization (e.g. semi-transparent bar with backdrop-blur, can be shown/hidden via a small toggle) OR as a narrow control bar (1–2 rows) directly adjacent (above/below) to the visualization — no large, separate control areas.
  - Compact typography (12–14 px) and tight spacing; the overall size of the applet should be appropriately small for embedding in text/slides.
- Responsive: 100% width of the container; the applet must look good at small sizes as well as in the large view. Preview tile (approx. 300x150 px): The platform shows EVERY applet also as a small preview tile (same HTML, no flag — only recognizable by the small container, e.g. height < 200 px; NOT clickable there → the initial state without click/start button must already show something meaningful). The full functionality/description need not be visible there — controls/texts may be dropped completely —, but the core message should come across visually clearly (visualization visible and recognizable, not covered by controls, no empty area). Recommendation: no border/rounded corners around the visualization in the tile (the tile already has its own frame) — in the normal view they are fine. Adapt canvas/chart/Three.js renderers dynamically to the container size (e.g. ResizeObserver or window resize listener) — NO fixed pixel sizes for the root layout.
- Narrow windows (phone, approx. 360 px wide, but normal height — the full functionality remains accessible here): the layout must work there without horizontal scrolling and without overlapping/cut-off controls (e.g. let the control bar wrap, react to the container width via media query/ResizeObserver). If it gets too tight, make less important controls/info toggleable behind a small toggle (icon see below) instead of squeezing everything; the visualization has priority.
- The initial size can be 0×0: only draw/animate once width and height are > 0 (otherwise retry in the next frame or via ResizeObserver).
- Height (IMPORTANT): The applet specifies its desired height in px in the <head>: <meta name="aicampus-height" content="450"> (typically 300–500). The embedding iframe gets this height if there is space — otherwise (e.g. max height in slides) less. The layout must therefore fill the ACTUAL iframe height and adapt to it: html, body { height: 100%; margin: 0 } (+ box-sizing: border-box), root as flex column (height: 100%), control bars with fixed height (flex: none), the visualization (canvas/SVG/chart/3D) with flex: 1; min-height: 0 — take its size from the container via ResizeObserver. NO 100vh/vh units, NO window.innerHeight for layout, NO fixed pixel heights for the visualization. Only pure text/form applets without visualization may be content-driven (height: auto) without the meta tag. Scrollbars only as a last resort if the content does not fit despite adaptation.
- Camera/microphone (only if the request really needs it, e.g. live image processing or spectrum): declare in the <head>: <meta name="aicampus-permissions" content="camera microphone"> (only what is needed) — without the tag the platform blocks getUserMedia. Request the stream ONLY after a click on a start button (never on load), offer a stop button, display denial/errors in a friendly way. Process everything locally in the browser; NO Web Speech API (SpeechRecognition sends audio to Google).
- Maximize (OPTIONAL — only if a large view adds real value, e.g. complex/detailed visualizations, 3D, simulations with many controls; NOT for simple/small applets or static sketches — then do not add a button): The platform provides window.AICampus. AICampus.toggleExpanded() (or AICampus.setExpanded(true|false)) lays the applet over the whole browser window and back (Esc works too). Offer a small, unobtrusive icon button for this (icon see below) — by default ALWAYS in the top right corner of the applet (do not place other elements there / keep the space free), only show it if window.AICampus && AICampus.canExpand. Icon/tooltip follow the state: AICampus.expanded or window.addEventListener("aicampus-expanded", e => … e.detail.expanded …). The layout adapts to the new size via ResizeObserver (see height).
- Icon suggestion for a uniform design (inline SVG, viewBox="0 0 24 24", fill="none", stroke="currentColor", stroke-width="2", stroke-linecap="round"; button approx. 28 px, semi-transparent light background): maximize <path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M16 21h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>, minimize <path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M16 21v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3"/>, show/hide controls "⋮" <circle cx="12" cy="5" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="12" cy="19" r="1"/> (left of the maximize button), navigation (e.g. switching between views/chapters/levels of the applet) "☰" <path d="M4 6h16M4 12h16M4 18h16"/>. Deviations are allowed if they suit the applet better.
- Graded exercise? See TASK MODE below (only use it if the request asks for a task/grading/points).
- Light, clean look, well readable typography, modern and tidy, matching a Tailwind-style platform.
- Important elements should get their own background so that the background of the script or slides does not shine through distractingly.
- ALL UI texts preferably with a bit of padding and margin (still space-saving).
- Textbook quality: precise labels, legends, sensible default values, smooth interaction (e.g. sliders, buttons, hover tooltips; OrbitControls for Three.js).
- Performance: requestAnimationFrame for animations, no busy loops.
- With Three.js: WebGLRenderer with antialias, sensible camera/lights/scene, OrbitControls, correct resize handling (update renderer size + camera aspect).
- With Chart.js: maintainAspectRatio: false and a flex: 1 container (see height).
- With Plotly: Plotly.newPlot(el, traces, layout, { responsive: true }) in a flex: 1 container (see height).

""" + APPLET_MEDIAPIPE_DOC + APPLET_TASK_MODE_DOC

APPLET_PROMPT_TEMPLATE = """\
You are an expert in interactive visualizations and software for
teaching purposes. You create (or revise) an HTML applet for a
course platform — interactive by default, on request also as a simple,
non-interactive sketch/FIGURE (see "Kind of applet").

REQUEST:
{{ prompt }}

ALLOWED FIELDS — answer with a valid JSON object. ONLY these keys are allowed — any other key is IGNORED by the system:
{{ generate_list }}
Every key in the list is OPTIONAL: If the instruction does NOT affect a field's content and the field already has content, simply OMIT the key — the existing value then stays unchanged. If the field is to be changed, provide the updated value. For fields WITHOUT existing content the key is MANDATORY.
{% if existing_media and '"media"' in generate_list %}
Also: For purely local changes to the existing code, the key "media" may be replaced by "media_edits" (format see below).
{% endif %}
{% if existing_media %}

EXISTING APPLET — revise it according to the request (keep working parts,
do not redesign without reason):
```html
{{ existing_media }}
```
{% endif %}
{% if has_image %}

REFERENCE IMAGE:
An image has been attached (medium from the course media library or
uploaded/drawn). Use it as the basis for the applet:
- Reproduce its content (figure, diagram, circuit, geometry, formulas, …) faithfully in your code — labels, units, structure and colors as depicted. Do NOT invent anything that is not visible.
- If the request asks for CONVERTING the medium into an INTERACTIVE applet: extend the reproduction with didactically meaningful interactivity (parameters via sliders, switches/steps, tooltips, animation).
- If the request only asks for a simple SKETCH: faithful, tidy reproduction WITHOUT interactive elements (see "Kind of applet").
{% endif %}
{% if console_errors %}

CONSOLE ERRORS (from the applet preview):
While loading/running the applet, the following errors were reported in the web console:
{% for err in console_errors %}
{{ loop.index }}. {{ err }}
{% endfor %}
Use these errors as a diagnostic hint: If the request concerns them (or the applet is obviously broken), analyze the cause and fix the code. Make sure the new/changed code paths do not reintroduce these error causes — leave working, unaffected areas unchanged.
{% endif %}
{% if current_title %}

EXISTING TITLE:
{{ current_title }}
{% endif %}
{% if current_description %}

EXISTING DESCRIPTION:
{{ current_description }}
{% endif %}
Kind of applet (depending on the request):
- Default: INTERACTIVE applet with controls (sliders, buttons, steps, animation, hover tooltips …).
- On request also a SIMPLE, NON-INTERACTIVE SKETCH/FIGURE: then a clean, static SVG (textbook quality, vector-based, precise labels/formulas) inside the complete HTML document — NO controls, NO animation, NO state.

""" + APPLET_RULES + """

Answer:
Answer ONLY with a valid JSON object (no code blocks, no additional text). ONLY the keys listed under "ALLOWED FIELDS" are allowed — any other key is IGNORED by the system:
{% if '"title"' in generate_list %}- "title": Short, meaningful title for the applet (max. 8 words).
{% endif %}{% if '"description"' in generate_list %}- "description": Short description (2-4 sentences) of what the applet shows/enables and which teaching content it fits.
{% endif %}{% if '"media"' in generate_list %}- "media" OR "media_edits" (exactly one of them):
  - "media": The complete HTML file of the applet as a string (incl. <!DOCTYPE html>). Use this key for NEW applets and for larger revisions.
  - "media_edits": Only for EXISTING applets and SMALL, local changes — a list of edit objects of the form {"op": "replace_span", "old": "<exact text that occurs EXACTLY ONCE in the existing HTML>", "new": "<replacement>"}. Use the shortest possible unique snippets for "old" (a single line or a short fragment, never the whole document).
Make sure "media" and the edit strings use correct JSON escaping (especially backslashes and quotes).
{% endif %}"""
