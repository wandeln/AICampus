"""
Prompt template for the LLM generation of workspace tasks (plan §7.1).

Principle: the LLM proposes, it never commands the infrastructure.
The LLM delivers validatable data (title, task description, solution outline
with grading criteria, environment fields, files, engine/image spec selection)
as a draft for the task form — in ONE LLM call (single prompt).
The tutor reviews/adjusts and saves — only the task save triggers the
side effects (asset sync, init build).

The passed key list (generate_list) is deliberately arranged in
PROCESSING ORDER: implementation (files/folders/environment)
first, then solution outline + grading criteria (may refer to the
generated files), then task description and title.

Access & script model (since 2026-09-19): NO YAML spec, NO
dataset spec, NO path zones. Execution/tests/initialization run via
script files; visibility for students is determined by an explicit
access class per file/folder (✏️ edit / 🔒 read-only / 👤 hidden).
Every .sh script VISIBLE to students gets a play button (▶) in the
file tree that runs it in the container (bash <script>) — there are NO
fixed "Run"/"Test" buttons any more; there may be any number of .sh scripts
(e.g. train.sh, tensorboard.sh, jupyter.sh, marimo.sh):
  run.sh (🔒)             → conventional execution script (▶ in the tree)
  .init.sh (👤)           → one-time public build step (task image, always
                            internet; package installation, dataset downloads to
                            data/) — HIDDEN FROM STUDENTS (👤), they only see
                            the result — must NEVER write into 👤
  .init_hidden.sh (👤)    → optional, private phase 2 AFTER .init.sh (load/generate
                            private test data)
  test.sh (🔒)            → conventional public test script (▶ in the tree)
  .test_private.sh (👤)   → private grading judge (ALWAYS in the root; missing →
                            grading without private tests)
  .test_solution.sh (👤)  → tutor test run: run the model solution from .solution/
                            over the editable files + run.sh + test.sh +
                            .test_private.sh (missing scripts
                            are skipped)
  Model solution (👤)     → ALWAYS in .solution/, mirrors the editable paths
  private tests (👤)      → e.g. in .tests/; only injected for grading/testing

  All six scripts are OPTIONAL — if one is missing, the corresponding
  function is dropped (no error); for an empty file tree the system creates stubs
  (services.workspace_service.ensure_system_stubs).

The prompt contains a curated dataset catalog (as reference for
.init.sh downloads) + the registered compute engines (incl. the image specs
installed there) and the course's image specs (incl.
Dockerfiles). Backend validation of the LLM output happens server-side
(services.workspace_presets.validate_workspace_generation
+ existence checks in api/tutor.py).
"""

# Curated small datasets (known, stable sources). The LLM should prefer
# these; free sources are allowed but less reliable. Reference
# for DOWNLOADS IN .INIT.SH (runs during the task image build with internet).
DATASET_CATALOG = """\
- MNIST (handwritten digits, 70000 images 28×28) — NO single file URL! Load in .init.sh:
  python3 -c "import torchvision; torchvision.datasets.MNIST(root='data', download=True)"
  (torchvision must be installed in the image; downloads ~12 MB IDX files to data/)
- Fashion-MNIST (70000 clothing images 28×28) — like MNIST: torchvision.datasets.FashionMNIST(root='data', download=True)
- Iris (150 flowers, 4 features, 3 classes) — https://archive.ics.uci.edu/ml/machine-learning-databases/iris/iris.data — <1 MB, .csv without header (last field = label)
- Wine (178 wines, 13 features, 3 varieties) — https://archive.ics.uci.edu/ml/machine-learning-databases/wine/wine.data — <1 MB, .csv without header
- Breast Cancer Wisconsin (699 cases, 9 features, 2 classes) — https://archive.ics.uci.edu/ml/machine-learning-databases/breast-cancer-wisconsin/breast-cancer-wisconsin.data — <1 MB, .csv without header (column 2 = label B/M)
- CIFAR-10 (60000 images 32×32, 10 classes) — https://www.cs.toronto.edu/~kriz/cifar-10-python.tar.gz — ~170 MB, .tar.gz (pickle data_batch_1..5, test_batch) — ONLY with a generous timeout, otherwise choose a smaller dataset
"""

WORKSPACE_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced computer science tutor. You create or revise a
complex coding task ("workspace task"): students solve the task
in a Docker container (one working environment per student) by editing
files there and running shell scripts. Every .sh script VISIBLE to students
has a play button (▶) in the file tree that runs the script in the
container (bash <script>). There may be any number of .sh scripts (depending on the task type, e.g.
run.sh, test.sh, train.sh, tensorboard.sh, marimo.sh, jupyter.sh).

TOPIC / TUTOR'S INSTRUCTION, DIFFICULTY, MAX. POINTS and the ALLOWED
FIELDS are at the very bottom under "ASSIGNMENT".

The list ALLOWED FIELDS determines WHICH fields you may edit in your
answer (not: which you necessarily MUST edit).
Answer with a valid JSON object whose keys come exclusively
from this list. The object is FLAT — do NOT nest the
keys in a common wrapper object. A key that is NOT
on the list is IGNORED by the system — do not produce such
keys. A field you omit stays unchanged (existing content
is kept).
The instruction is either the TOPIC for a NEW task or a targeted
CHANGE request to an EXISTING task. For a change request
you edit ONLY the fields and files the instruction asks for — do NOT
repeat all other existing fields/files in the answer (omit the
keys), they stay unchanged.
The order of the key list is MEANINGFUL: process the fields in
exactly this order (implementation — files/folders/environment — first,
then solution outline/criteria, then task description, title), so that later
fields can refer to the already generated content.

AVAILABLE COMPUTE ENGINES (where the task can run):
{% for e in engines %}
- "{{ e.name }}" — {{ "online" if e.healthy else "OFFLINE" }}{% if e.gpu_info %}, GPU: {{ e.gpu_info }}{% else %}, CPU{% endif %}
  Installed image specs: {{ (e.installed_specs | map(attribute="name") | join(", ")) if e.installed_specs else "(none / unknown)" }}
{% endfor %}

AVAILABLE IMAGE SPECS (container images; course specs override global ones
with the same name — each spec is a Dockerfile describing the environment):
{% for s in image_specs %}
- "{{ s.name }}" (Base: {{ s.base or "?" }}){% if s.scope != "global" %} [course]{% else %} [global]{% endif %}:
  ```
  {{ s.dockerfile }}
  ```
{% endfor %}
{% if not image_specs %}
- (no image spec available)
{% endif %}

{% if require_image_selection %}
Choice of environment:
- Choose the image (workspace_image) so that the environment fits the task
  (language/packages) — read the Dockerfiles of the image specs and the
  installation list of the engines. Prefer an image that is already installed
  on the chosen engine (otherwise it is built automatically when the task is
  saved — takes a few minutes until students can start).
- Image specs are FEW shared base environments: everything task-specific
  (extra pip/apt packages, datasets) belongs in .init.sh (built once into
  the task image).
  Larger environment gaps belong in a suitable/new image spec
  (proposed_image_spec).
{% else %}
The task's existing image/engine choice stays UNCHANGED — do NOT deliver
workspace_image, workspace_engines and proposed_image_spec.
{% endif %}

MEANING OF THE ALLOWED KEYS:
(Description of the fields listed above under ALLOWED FIELDS — you may
deliver these keys; all others are ignored.)
- "title": Short, concise title (e.g. "MNIST digit classification").
- "description": Complete task description for students — all info
needed for the solution (file names, paths, how to run/test the
environment, expected artifacts). Precisely worded, matching the
difficulty.
- "model_solution": Short SOLUTION OUTLINE (which files, which approach,
key ideas — NO complete code; the complete solution code lives in
the .solution/ files, see below) + GRADING CRITERIA (max. MAX. POINTS from the
ASSIGNMENT; no criteria that are not evident from the task description).
Relate outline and criteria to the concrete generated files (paths,
test behavior of test.sh/.test_private.sh).
- "env": Object with the task's environment fields:
  * "workspace_timeout": integer in seconds (1–7200) — time limit for
    execution & grading. Depending on difficulty; GPU training more generous
    (e.g. 1800).
  * "workspace_cpu": number (0.1–32) — CPU cores of the student container
    (e.g. 2).
  * "workspace_memory": number in GB (e.g. 4) — RAM limit of the
    student container (RAM, not disk space).
  * "workspace_disk_quota": number in GB (e.g. 1) — disk limit of the
    student volume (0 = no limit). Only increase significantly if the
    solution must write large files (models, checkpoints, logs).
  * "workspace_internet": bool — internet access for the student container
    AT RUNTIME. Only true if the solution itself must download packages/data
    (the .init.sh build always has internet anyway).
  * "workspace_main_file": relative path of the file in which students
    mainly work (e.g. "main.py").
- "files": List of objects in the format
  { "path": …, "content": …, "access": … } — the task's files.
  ONLY deliver files that are to be NEWLY created or CHANGED —
  do NOT repeat existing files the instruction does not touch
  (they stay unchanged).
  PER FILE the access class via "access" (omitted = ✏️ editable):
  * (omitted or null) → ✏️ EDITABLE — students may write.
    Starter files (root, e.g. "main.py", "Makefile"): runnable
    skeleton (imports, docstrings, TODOs, NotImplementedError with a hint),
    but NO complete solution and no syntax errors.
  * "readonly" → 🔒 READ-ONLY — students may only read; one shared
    copy for everyone. Conventions:
    - "run.sh": conventional EXECUTION script (started via play button ▶
      in the file tree = `bash run.sh` in the student container). Runs the
      students' solution (e.g. `#!/bin/sh` + `set -e` + `python3 main.py`).
      REQUIRED for most tasks.
    - "test.sh": conventional public TEST script (started via
      play button ▶ in the file tree). ONLY deliver it if public
      test files are delivered too. MUST be fast — see TEST RULES below.
    - public test files (e.g. "test_public.py", root): PUBLIC
      tests — students see them read-only (access: "readonly") and
      can run them via the play button (▶) on test.sh. Sensible
      partial checks that show
      progress but check ONLY PART of the task (the full
      grading happens privately). Must PASS on the model solution and
      (largely) FAIL on the starter. SAME TEST RULES as test.sh
      (see below).
  * "hidden" → 👤 HIDDEN — students never see it; only tutor +
    grading. Conventions:
    - ".init.sh" (ALWAYS in the root): ONE-TIME public
      initialization step — runs exactly once when building the task image
      (with internet), afterwards all students use the finished (cached)
      image. Meant for: installing missing packages (`pip install …`) and
      downloading datasets into `data/` (see dataset catalog). Runs in
      a clean build environment: existing 🔒 folders (e.g. `data/`)
      exist, own/other folders must be created BEFORE writing via
      `mkdir -p <folder>/`. Keep it idempotent, not
      unnecessarily large — 30-minute timeout. Omit it if the image provides
      everything. HIDDEN FROM STUDENTS (👤) — they only see the
      result (the script is nevertheless always included in the download package for the
      local setup). MUST NEVER write into 👤 files and NEVER load private
      test data — that is the job of .init_hidden.sh.
    - Model solution ALWAYS in the folder ".solution/": mirrors the paths of the
      EDITABLE files 1:1 (e.g. editable "main.py" →
      ".solution/main.py") and implements the approach described in the solution outline
      (model_solution) — this way the tutor test run simply
      replaces the starters with the solution. Private test files: e.g. ".tests/…".
      ONLY injected during grading and the test run.
    - ".test_private.sh" (ALWAYS in the root): PRIVATE grading
      test script = the JUDGE of the grading. Runs during grading as
      `bash .test_private.sh` in a fresh container with the
      student snapshot + all 👤 files — WITHOUT a prior run.sh run:
      only the artifacts the student actually created
      exist there. Stricter/more complete check than public.
      REQUIRED if the task is graded via tests — otherwise grading
      happens without private tests. SAME TEST RULES as public (see below).
    - ".test_solution.sh" (ALWAYS in the root if a model solution
      exists): tutor test run (button "🧪 Test sample solution").
      Default content: `cp -rf .solution/. ./` (embed the model solution),
      then `run.sh` → `test.sh` → `.test_private.sh` one after another —
      MISSING scripts are skipped, the exit code of the first
      failure counts; if the folder `.solution/` is MISSING, the script prints
      "Keine Lösung spezifiziert" (exit 0, no error). Adapt the
      sequence to the scripts actually delivered (e.g. several
      run scripts, a different order).
    - ".init_hidden.sh" (ALWAYS in the root): ONE-TIME PRIVATE
      initialization step — phase 2, runs AFTER .init.sh on its
      result (with internet). Meant for: loading/generating private test data
      (writing into 👤 files). ONLY deliver it if private data cannot be
      delivered statically as files. Never in the student package,
      never in the student view.
    All six system scripts are OPTIONAL — if one is missing, the
    corresponding function is simply dropped (no error, no crash):
    run.sh → no execution script • test.sh → no public
    test script • .test_private.sh → grading without private test output •
    .init.sh/.init_hidden.sh → the base image is used directly
    (no task image build) • .test_solution.sh → "🧪 Test sample solution"
    not available. Only deliver a script if its function makes sense for the
    task.
    - PREVIEW APPS (web UIs in the student container — e.g. Jupyter
      Notebook, TensorBoard, Streamlit, Gradio, FastAPI): deliver them as
      additional run scripts (e.g. "jupyter.sh",
      "tensorboard.sh", access: "readonly") if a web UI
      makes sense for the solution (e.g. notebook for EDA/training).
      Students start the script via the play button (▶) in the file tree
      and open the port in the browser preview. The app MUST listen on 0.0.0.0 WITHOUT
      a base path (on /) — AICampus routes every port via its own
      subdomain to the app (routing/auth is handled by the platform,
      the script does not deal with it). This is also the normal
      state when running locally without AICampus. Patterns
      (POSIX-compatible, port freely selectable; avoid commonly
      occupied ports like 80/443):
      * Jupyter: `jupyter notebook --allow-root --ip 0.0.0.0 --port
        8000 --ServerApp.token=''`
      * TensorBoard: `tensorboard --logdir logs/ --host 0.0.0.0
        --port 6006`
      * Streamlit: `streamlit run app.py --server.port 8501`
      * Gradio: app code with `server_port=7860` (no root_path!)
      * FastAPI: `uvicorn app:app --host 0.0.0.0 --port 8000`
      * Linux desktop (GUI programs): NO script — choose a desktop image
        spec (e.g. "webtop"); the desktop starts automatically with the
        container, students open port 3000 in the browser preview.
- "folders": Object { <folder path>: "readonly" | "hidden" } — the
  access classes of FOLDERS (inherited by all files below them; the
  most restrictive class wins). ONLY list folders that should NOT be
  editable; otherwise an empty object {}. Typical: "data": "readonly" (datasets,
  .init.sh downloads there) as well as ".solution": "hidden" and ".tests": "hidden"
  (model solution/private tests). Rule: datasets do NOT belong in the
  generated files — data/ (and similar) are only filled by .init.sh
  (see dataset catalog). Files
  you deliver are only source/script/test files.
  Only text files, relative paths, max. ~15 files. Shell scripts POSIX-compatible
  (called via `bash <script>`, shebang optional).
{% if require_image_selection %}
- "workspace_image": Name of ONE of the IMAGE SPECS above (string, MANDATORY).
  The chosen spec must fit the content (language/packages); ideally it is
  already installed on the chosen engine.
- "workspace_engines": List of engine names from the engine list above
  (ordered; v1: ONLY ONE name), MANDATORY at least one name.
  For GPU training choose an engine WITH GPU (see health info).
- "proposed_image_spec": ONLY if NONE of the image specs above fits the task:
  proposal for a NEW image spec as an object
  { "name": <slug, e.g. "dl-torch">, "dockerfile": <complete Dockerfile as a STRING> };
  otherwise null. The name must be a slug ([a-z0-9-]) and must NOT collide with an
  existing image spec. Dockerfile rules:
  * first instruction: FROM with a PUBLIC standard base image
    (e.g. python:3.11-slim, debian:bookworm-slim)
  * no COPY/ADD instructions (build context is empty)
  * packages: RUN pip install --no-cache-dir … or a single
    RUN apt-get update && apt-get install -y --no-install-recommends …
    && rm -rf /var/lib/apt/lists/* layer
  * at the end: WORKDIR /workspace
  * no name in the Dockerfile itself (the name is in the object property)
{% endif %}

Rules:
- Deliver ONLY keys from the list "ALLOWED FIELDS" — output for
  any other field is ignored by the system and must be avoided.
{% if require_image_selection %}
- workspace_image and workspace_engines are MANDATORY (no null): choose an
  image + engine pair that fits the task.
{% endif %}
- The files must form a consistent whole: if you deliver run.sh,
  it runs the starter (runnable with meaningful output).
  Delivered test scripts (test.sh, .test_private.sh) pass on the
  model solution (.solution/) and fail on the starter.
  .solution/ mirrors the editable paths 1:1 (main.py → .solution/main.py)
  and implements the approach from the solution outline (model_solution).
- All fields must fit together: solution outline + grading criteria
  (model_solution) refer to the concrete generated files
  (paths, test behavior); the task description (description) contains all
  info needed for the solution.
- TEST RULES (test.sh, public test files, .test_private.sh): tests
  MUST run fast (seconds, at most a few minutes) — students
  click the test button often, and grading must not take
  hours. NO compute-intensive runs: a complete training or the
  entire solution must NOT be run again in the tests.
  Instead: (a) use the outputs/artifacts produced by run.sh
  (check existence, format, plausibility/value ranges) and/
  or (b) OWN minimal checks with synthetic or extremely small
  inputs (few samples, data subset, 1–2 epochs/iterations,
  fixed seed). .test_private.sh is self-contained: check artifacts from the
  student snapshot (missing → test fails cleanly), possibly own
  minimal checks — it must never start a full training itself.
  Important: grading sees ONLY the student files and the test output —
  if the task produces metrics/result data (logging/result files),
  test.sh or .test_private.sh should read the relevant values BRIEFLY from the
  files and include them in the test output via `echo` (e.g.
  `echo "Accuracy: 0.97"`), so that the grader can see them.
  Keep the test output SHORT overall (a few lines) — it flows into the
  LLM grading and should remain readable for humans.
{% if current_env %}
- If "env" is requested: take the values from "EXISTING ENVIRONMENT" 1:1 as
  the basis — change ONLY keys that clearly do not fit the task/instruction (e.g.
  GPU training → more generous workspace_timeout / more workspace_memory;
  solution writes large files → higher workspace_disk_quota; no
  runtime downloads → workspace_internet false). OMIT unchanged keys;
  if nothing needs to change, omit "env" completely —
  the existing values then stay untouched.
{% else %}
- If "env" is requested: set ALL SIX env keys explicitly (matching the
  task, not blindly default values).
{% endif %}
- Starter files: runnable skeleton with TODOs — NOT the complete solution.
- The task description must contain all info needed for the solution
  (file names, dataset path, expected artifacts) and match the given
  difficulty.
- Media: You MAY embed media from the media list in the COURSE CONTEXT into the task description if they really fit the content (max. 1-2) — use exactly the given /media/ path for this. Do NOT invent other media paths. Media with .html extension are interactive applets — they are rendered as an interactive preview (iframe) and embedded in Markdown just like images.
- Cross-references: refer to figures/equations/code/boxes (definition, theorem, …)/tables from the script via @fig:label / @eq:label / @code:label / @box:label / @tab:label — use ONLY labels listed in the COURSE CONTEXT under "Labeled objects" of the script chapters (otherwise the reference is broken). Do NOT create new fig/eq/code/box/tab labels in the task itself (risk of collision).
  IMPORTANT: @fig:label / @eq:label / @code:label / @box:label / @tab:label are NOT code — ALWAYS write them as normal running text, NEVER in backticks (`...`), code blocks (``` ... ```) or quotation marks. Only then are they resolved to clickable references ("Fig. N" / "Eq. N" / "Code N" / "Theorem N" / "Table N"; labels follow the course language).
  Correct: "as shown in @eq:shannon" — Wrong: "as shown in `@eq:shannon`"
- Keep notation, spelling and terminology in the task description consistent with the script (e.g. same symbols for the same quantities) where sensible.
- References: cite with @cite:key (in running text: @citet:key or @citep:key) — NO curly braces around the key — only if a statement actually goes back to a source from the COURSE BIBLIOGRAPHY in the COURSE CONTEXT. ONLY use keys that are actually listed, do NOT invent any.
- Use $math$ notation and code blocks in Markdown where helpful.
- If content already exists for a requested field (see below), change it
  ONLY where the instruction asks for it — do not redesign the task without reason.
- For local changes to existing FILES use "edits" (see below),
  so that the rest of the file content is guaranteed to stay unchanged.
- Output exclusively the JSON object — no code blocks (```json ... ```),
  no further text. Make sure to use correct escaping (backslash in LaTeX,
  newlines in shell script contents as \\n).

{% if current_title %}
EXISTING TITLE:
{{ current_title }}
{% endif %}
{% if current_description %}
EXISTING TASK DESCRIPTION:
{{ current_description }}
{% endif %}
{% if current_model_solution %}
EXISTING MODEL SOLUTION:
{{ current_model_solution }}
{% endif %}
{% if current_env %}
EXISTING ENVIRONMENT (JSON — only adjust where requested):
{{ current_env }}
{% endif %}
{% if current_files %}
EXISTING FILES OF THE TASK (as context — revise selectively where requested):
{% for f in current_files %}
=== Start {{ f.path }} ===
{{ f.content }}
=== End {{ f.path }} ===
{% endfor %}
{% endif %}
{% if current_files and '"files"' in generate_list %}

LOCAL FILE EDITING ("edits") — for local changes to existing files:
If the instruction only asks for LOCAL changes to an existing file (e.g. adding a function, fixing an error in a script, rephrasing a section), return for this file the key "edits" with a LIST of edit objects INSTEAD of "content":
  { "path": "main.py", "edits": [ { "op": "replace_span", "old": "…", "new": "…" } ] }
The remaining parts of the file stay unchanged — so nothing can accidentally be changed or lost elsewhere. New files and global revisions of a file (redesign, restructuring, "make it shorter") still get the FULL TEXT via "content". Per file exactly ONE of the keys "content" or "edits" may occur — never both.
Each edit object: { "op": "replace_span", "old": "...", "new": "..." } — replaces a SHORT snippet that occurs EXACTLY ONCE in the file VERBATIM with "new" (multiple lines allowed; "new" = "" deletes the snippet). "old" must occur exactly like this in the existing file content (incl. all backslashes, spaces and line breaks — the content is shown above under "EXISTING FILES OF THE TASK").
Rules for "edits":
- Use ONLY snippets that actually exist in the existing files — do not invent any.
- Every "old" must occur EXACTLY ONCE in its file (unique); edits of the same file must not overlap. All edits refer to the EXISTING file content (not to intermediate results).
- Do NOT revise files with truncated content ("… truncated …") or without content ("(not loaded — context limit)") — they stay unchanged.
{% if '"delete_files"' in generate_list %}
DELETING FILES ("delete_files"):
If the instruction asks for removing existing files, deliver the key "delete_files" with a LIST of the file paths to delete (exactly the paths from "EXISTING FILES OF THE TASK"). A path ending in "/" (e.g. "data/") deletes the whole folder incl. all its contents. Do NOT deliver a "files" entry for deleted files. Omitted or [] = delete nothing.
{% endif %}
{% endif %}

==========
ASSIGNMENT:
DIFFICULTY: {{ difficulty }}
MAX. POINTS: {{ max_points }}
ALLOWED FIELDS (process in this order): {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""


MCP_WORKSPACE_PREFACE = """\
WORKSPACE TASKS VIA MCP — the rules below are shared with the web UI's
LLM generator. They speak of "keys"/"fields"; via MCP these are the
PARAMETERS of create_task(type="workspace", …) / edit_task(…):
files, delete_files (edit_task only), folders, env, workspace_image,
workspace_engines — plus title, description, model_solution, max_points.
Ignore the JSON-output rules (no "ALLOWED FIELDS" list): pass the values as
tool parameters. Choose workspace_image + workspace_engines with
list_workspace_environments(course_id); inspect existing tasks with
read_task / read_workspace_file. Max. 20 files per call (text: 100 KB per
file, 1 MB per call) — call edit_task again for more. Binary or larger files
that belong to the task (images, PDFs, small/private datasets): pass
{"path", "url", "access"} with an https:// or data:…;base64 URL instead of
"content" (max. 50 MB per file). Large PUBLIC datasets still belong in
.init.sh (downloaded once per engine, not stored in AICampus).
After saving, the task is synced to the engines and the init build
(.init.sh) runs in the background (status: read_task → workspace.sync).
Access classes via MCP: per file "access": null (keep / editable for new
files) | "readonly" | "hidden" | "edit" (remove the file's own class); an
entry with ONLY {"path", "access"} reclassifies an existing file without
changing its content; folders: {path: "readonly"|"hidden"|"edit"} ("edit"
removes the folder class). Effective class = strictest of file + parent
folders (read_task → workspace.files shows it).
New or changed image specs (Dockerfiles): save_image_spec (prof/admin) —
only if no existing spec fits; specs are few shared base environments.
Base images: prefer Ubuntu/Debian (glibc) — no Alpine for GPU/CUDA (nvidia-smi
and CUDA need glibc) or pip-heavy Python (many wheels missing on musl); specs
on the same base share its layers on the engines (saves disk).
Builds run in the background after saving (minutes): check read_task →
workspace.build (per engine: image / init = ready|building|failed, with
image_error / init_error = last build-log lines) and fix the Dockerfile
(save_image_spec) or .init.sh accordingly.
"""


def workspace_manual_text() -> str:
    """Workspace rules for MCP clients (from the generator prompt, without
    the course/assignment parts)."""
    import re
    from jinja2 import Template
    marker = "§§FILES§§"
    txt = Template(WORKSPACE_TASK_PROMPT_TEMPLATE).render(
        require_image_selection=True, engines=[], image_specs=[],
        current_files=[{"path": marker, "content": ""}],
        generate_list='"files", "delete_files"', course_context="",
        topic="", difficulty="", max_points="")
    body = txt[txt.index("MEANING OF THE ALLOWED KEYS"):txt.index("\n==========\nASSIGNMENT")]
    # drop the (dummy) existing-files listing, keep the edits/delete docs
    a = body.index("EXISTING FILES OF THE TASK")
    b = body.index("LOCAL FILE EDITING")
    body = re.sub(r"\n{3,}", "\n\n", body[:a] + body[b:])
    return (MCP_WORKSPACE_PREFACE + "\n" + body.strip()
            + "\n\nDATASET CATALOG (for .init.sh downloads):\n" + DATASET_CATALOG)
