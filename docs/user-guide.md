# AICampus — User guide

Roles, enrollment, task types and course material in detail.
For lecturers, tutors and administrators.

---

## 1. Roles

AICampus distinguishes **global roles** (system level) and **course roles**
(per course):

| Global role | Description |
|---|---|
| **Admin** | Admin console: courses, users, global settings (LLM, LDAP, OIDC, compute), analytics, trash, LLM debug log. Full access to all courses, even without membership |
| **Staff** | Lecturers: like User, plus may create and duplicate courses and use the content gallery |
| **User** | Default (also for self-registered accounts) — permissions come from the course role |

| Course role | Can |
|---|---|
| **Prof** | Everything a tutor can, plus: course settings (title, description, language, teaser, enrollment, archiving, duplication, deletion), manage members and roles (incl. Prof), invite links, import wizard, course export/import, course compute engines, share media to the gallery |
| **Tutor** | Create/edit/release tasks, grade submissions and override feedback, score table + Excel export, edit lecture notes, slides, media, applets and references, manage course files and calendar, moderate the forum |
| **Student** | Read released notes and slides, solve tasks with instant feedback and hints, own scores, workspace IDE, ask questions, private notes, forum, calendar, course files |

## 2. Joining a course

- **Self-enrollment:** a Prof can open a course for enrollment (optional
  deadline and maximum number of participants). Open courses appear under
  "Discover courses"; non-members get a preview of the info page and
  released notes/slides.
- **Invite links:** token with validity period, optional usage limit and the
  role granted on joining.
- **Manual:** Prof/Admin searches a user and adds them with a role.
- **Archived courses** stay readable; submissions are no longer possible.

## 3. Task types

All task types support Markdown with LaTeX, points, deadlines, attempt limits,
visibility and drag-and-drop ordering. Tasks, chapters and
slides can be created and revised with the **AI chat** (or an external LLM via MCP).
**Socratic hints** (can be switched off per task) guide students towards the
solution without giving it away.

### 3.1 Text tasks

Free-text answer with Markdown & LaTeX. Students can turn a photo of a
handwritten solution into LaTeX (**handwriting → LaTeX**, vision model
required). The LLM grades with constructive feedback; tutors can override it.

### 3.2 Workspace tasks

Each student gets an **isolated Docker container** on a compute engine (local
or remote, optional GPU).

- **Browser IDE:** file tree, code editor, **terminal**, **web preview**
  (every web app the student starts in the container can be opened from the
  port list).
- **Task structure:** files (starter files, scripts) + environment settings
  (timeout, CPU/RAM, internet, disk quota, main file). Private files (sample
  solution, hidden tests) live only on the AICampus server and are injected
  **only for grading** into a fresh container — never into the student
  volume.
- **Access classes:** files/folders are 🔒 read-only, 👤 hidden (never
  visible to students) or ✏️ editable.
- **Image specs:** each task uses a Docker image (e.g. Python-ML, C++,
  webtop) from the global or course registry; the LLM can propose a new spec.
  Engines and GPU access are chosen per task. Saving the task builds the image
  on its engines automatically (first time: a few minutes); task-specific
  packages/datasets go into `.init.sh`.
- **Submission:** snapshot of the workspace (tar.gz). Tutors can open a
  submission in a separate **review workspace** and run it live; edits there
  are discarded.
- **Take it home:** students can download the task as a self-contained
  Docker Compose package and run it locally.
- **Sleep backups:** idle workspaces can be moved to the server and are
  restored when the student returns.
- **Degraded mode:** without a reachable engine the task stays visible;
  run/submit are disabled.

### 3.3 Test & verification scripts (workspace)

Verification uses shell scripts with fixed names in the **root** of the task
file tree (stubs are created when the task is saved — just edit them):

| Script | Access | Runs when |
|---|---|---|
| `.init.sh` | 👤 | On every task image build: creates/downloads the editable and read-only files |
| `.init_hidden.sh` | 👤 | After `.init.sh`: may write into hidden paths (e.g. `.solution/`, private test data) |
| `run.sh` | 🔒 | "▶ Run" button (student container) |
| `test.sh` | 🔒 (**students can read it!**) | "🧪 Test" button (student) + during grading |
| `.test_private.sh` | 👤 (never visible to students) | Only during grading, after `test.sh` |
| `.test_solution.sh` | 👤 | "🧪 Test sample solution" button (tutor): copies `.solution/` over the editable files and runs the tests |

**Grading flow:** disposable container (student snapshot + 👤 files,
`cwd=/workspace`) → `bash test.sh` → `bash .test_private.sh` (if present).
**Both outputs (stdout/stderr) go into the LLM grading prompt** and are shown
to tutors as run history. Exit code `0` = passed. Without test scripts the
LLM grades without test output. Both scripts always run (the second is not
skipped if the first fails — so all errors surface).

**Server probing pattern** (services do not start automatically in the
container): the script starts the service itself, probes it, then stops it —
deterministic and independent of what the student last did in the workspace:

```bash
#!/bin/bash
# .test_private.sh — grading container, cwd=/workspace
set -u
PORT=8080
FAIL=0

# 1) Apply the student's configuration (if present)
[ -f nginx.conf ] && cp nginx.conf /etc/nginx/nginx.conf
if [ -f site.conf ]; then
  mkdir -p /etc/nginx/sites-enabled
  cp site.conf /etc/nginx/sites-enabled/default
fi
[ -d html ] && cp -r html/* /var/www/html/ 2>/dev/null

# 2) Start the service
service nginx start
sleep 1

# 3) Probe
curl -sf "http://127.0.0.1:${PORT}/" -o /tmp/page.html \
  && grep -qi "welcome\|<h1" /tmp/page.html \
  && echo "OK: HTTP response with plausible content" \
  || { echo "ERROR: nginx does not answer correctly on port ${PORT}"; FAIL=1; }

# 4) Clean up
service nginx stop >/dev/null 2>&1
exit $FAIL
```

**C++** (build + output probes; a Makefile is used if present):

```bash
#!/bin/bash
set -u
if [ -f Makefile ]; then make -s solution; else g++ -O2 -std=c++17 -o solution main.cpp; fi \
  || { echo "ERROR: build failed"; exit 1; }
./solution > /tmp/out.txt 2>&1 || { echo "ERROR: exit code $?"; exit 1; }
grep -q "expected-output-1" /tmp/out.txt || { echo "ERROR: line 1 missing"; exit 1; }
echo "OK"
```

**Assembler:**

```bash
#!/bin/bash
set -u
nasm -f elf64 main.asm -o main.o || { echo "ERROR: NASM"; exit 1; }
ld -o solution main.o || { echo "ERROR: linker"; exit 1; }
./solution > /tmp/out.txt 2>&1 || { echo "ERROR: runtime"; exit 1; }
grep -q "42" /tmp/out.txt && echo "OK"
```

**Python/ML:** e.g. `python -m pytest tests/ -v` in `test.sh` — folder and
file names are free; the access class decides visibility (private test data
as 👤 files/folders).

**Best practices:**

- `set -u` yes, `set -e` **no** — run all probes and report the combined
  status (more signal for the LLM and the tutor).
- Probe against `127.0.0.1` (the container has its own loopback; tasks
  without internet can only test local ports). With internet enabled,
  probes may also check external endpoints.
- Always stop/clean up at the end.
- The output is the most important signal: clear "OK: …" / "ERROR: …" lines
  flow directly into the students' LLM feedback.
- `test.sh` is **readable by students** (🔒) — put only public checks there;
  the authoritative judge is `.test_private.sh`.

### 3.4 Multiple-choice tasks

Several questions per task with instant feedback. A **live dashboard** shows
the answer distribution, e.g. during a lecture. MC tasks can be embedded
interactively in notes and slides with `@task_mc:<id>`.

### 3.5 Upload tasks

Students submit one file (or a ZIP for folders, up to 200 MB). Tutors can
provide a template file and a sample solution file; the LLM grades the
submission against the sample solution.

### 3.6 Applet tasks

An interactive applet from the media library is the exercise; the applet
itself reports score, feedback and state. Embeddable via `@task_applet:<id>`.

### 3.7 External tasks

No submission and no LLM grading — tutors enter points and feedback (e.g.
for presentations or grades from other systems), so they count towards the
course score.

## 4. Course material

Course tabs: **Info, Lecture notes, Slides, Tasks, Overview** (tutor+),
**Forum, Members, Media** (tutor+), **References** (tutor+), **Settings**
(Prof). Students only see notes/slides/tasks once something is released.

### 4.1 Info page

Course description, teaser medium, **course files** (folder tree with
arbitrary files, download as ZIP), **course calendar** (one-off and weekly
events, group filters, personal iCal feed; all courses also appear in the
dashboard calendar) and a search across all course content.

### 4.2 Lecture notes

- Made of **Markdown chapters** with LaTeX, Mermaid diagrams, figures, boxes
  (hint, example, theorem, proof, …), columns, code and cross-references
  (`@sec:`, `@eq:`, `@fig:`, `@code:`, `@box:`, `@tab:`, `@task:<id>`).
- **Citations:** `@cite:key` from the course reference library; numbering
  and the reference list are generated automatically.
- **People:** `@username` (name, click opens a direct message) and
  `@profile:username` (profile card).
- Each chapter can be **released individually** and reordered by drag-and-drop. Autosave and **version
  history** with restore.
- Readers can **ask questions** about a passage (optionally anonymously);
  the LLM answers, everyone can follow up. Private **highlights and notes**
  are visible only to their author.
- Print / PDF and **HTML ZIP export** (offline copy) per chapter or for the
  whole script; optional table of contents.

### 4.3 Slides

- One Markdown document per deck, slides separated by `---` (sub-slides by
  `--`), speaker notes, rendered with **reveal.js**, automatic fit-to-slide.
- **Presentation mode** with pen, whiteboard and laser; these annotations are
  saved and can be **shared live** with students. Key **I** shows a QR invite
  link for guests without an account.
- Questions and notes like in the lecture notes; PDF and HTML export.
- Released per deck for students.

### 4.4 Media library

- Images (PNG/JPG/WebP/GIF, up to 20 MB), videos (MP4/WebM, up to 500 MB),
  SVGs and HTML applets per course, stored with UUID file names.
- The **vision LLM writes title & description** automatically. With an image
  endpoint configured, images can also be generated or edited by AI.
- Files can be **replaced** later (same path → references stay valid).
- **Embedding:** `![Title](/media/{course_id}/{file})` — served only to
  course members.
- **Usage tracking:** embeddings in notes, slides and tasks are detected
  automatically.

### 4.5 Applet studio

- Generate **interactive HTML or SVG applets** from a description or a
  **reference image** (from the media library or an uploaded photo/sketch).
- Edit manually in the code editor; applets are course media and can be
  embedded in Markdown.

### 4.6 Content gallery (Staff/Admin)

Lecturers share applets, images and videos across courses: search, likes,
import into their own course with credits.

### 4.7 References

- BibTeX-style library per course: add entries manually or **import BibTeX**.
- Cite in notes, slides and tasks via `@cite:key`.
- The import wizard can extract references from source documents.

## 5. Course material import (ZIP)

For Prof/Admin (course settings): upload existing material **as a ZIP** (up
to 500 MB; PDF, PowerPoint, Word, LaTeX, Markdown, images, …). Multi-step
**LLM wizard**:

1. **File analysis / staging** (several ZIPs can be merged)
2. **Media triage** (select/skip, preview)
3. **References** (BibTeX files + optional LLM extraction)
4. **Planning** of lecture note chapters, slide decks and exercises (editable)
5. **Generation** of chapters, slide decks and tasks

The job runs asynchronously with **pause / resume / cancel**, a limited number
of parallel LLM calls (protects the GPU) and previews (PDF → PNG). Scanned
PDFs are transcribed page by page by the vision model.

Separately, a whole course's material can be **exported and imported** as a
ZIP (course settings), e.g. to move it to another AICampus instance, and a
course can be **duplicated**.

## 6. Communication

- **Forum:** channels per course; all members can read, write and create
  channels. Renaming/deleting: creator or tutor/Prof. Deleting messages: own
  messages for everyone, any message for tutor/Prof. Reactions, unread badge,
  per-user **mute** per channel.
- **Direct messages and group chats** across courses (chat button in the top
  bar).
- **Notifications:** in-app bell and optional browser **web push**.
- **Profiles:** profile picture and public profile description (`/u/<username>`).

## 7. Overview & grading (tutor/Prof)

- **Score table** per course: all students × tasks.
- **Grading workflow:** open a submission, read the LLM feedback,
  **override** points/feedback.
- **Excel export** (.xlsx) of the scores.
- **Challenges:** named task filters with their own score, average and
  percentile for students.
- **Usage analytics** per course (course settings) and globally (admin
  console) — collected in-house only.

## 8. Student view

- Dashboard: own courses, calendar, scores and challenges.
- Solving a task: editor per type, instant feedback after submitting,
  hints, attempt counter, deadline, history of own submissions.
- Progress: points, progress bars and medals per task (bronze ≥ 70 %,
  silver ≥ 80 %, gold ≥ 90 %, platinum = 100 %), course average and
  percentile.
- **Settings:** name, password (LDAP/OIDC accounts: managed externally),
  profile picture, **UI language**, push notifications, MCP connection,
  account deletion.

## 9. Languages

- Every user chooses their **UI language** in the settings (default: browser
  language, otherwise English).
- Every course has a **course language** (course settings; new courses use
  the creator's UI language). It controls labels in the content (e.g. "Fig." /
  "Abb."), exports and the language of LLM output (feedback, hints,
  generated material). Questions and chat are answered in the asker's
  language.
- A course in several languages = several courses (e.g. duplicate + translate).

## 10. AI assistants via MCP

Users can connect MCP clients (e.g. Claude, ChatGPT) under **settings → MCP
connection** (personal token or OAuth). Students can read released content;
tutors/Profs with write access enabled for a course can also create and edit
chapters, slides, tasks, applets, images, references and calendar events.
Every edit is versioned and can be restored.

## 11. Trash & versions

Deleting courses, tasks and content moves them to the **trash** (restorable);
permanent deletion happens after the retention period (default 90 days) or
manually. Lecture notes, slides, tasks and applets keep a **version history**.

## 12. Security

- **Workspace containers:** no network by default (internet opt-in per
  task, internal networks always blocked), CPU/RAM/PID limits, disk quota,
  only `/workspace` is persistent (system installs are ephemeral).
- **Auth:** JWT in httpOnly cookies, salted password hashes, optional LDAP /
  OIDC, role-based access (global + course roles).
- **Compute agent:** reachable only on localhost / the Compose network /
  via SSH tunnel; every request carries a short-lived HMAC token.
- **Media/avatars:** unguessable file names; in production served by nginx.
