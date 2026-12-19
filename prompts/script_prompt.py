"""
Prompt template for LLM-assisted generation/modification of
script chapters (lecture script made up of several Markdown files).

The LLM receives: topic/instruction, the fields to generate (title,
content, internal summary), the other chapters of the script
(incl. their internal summaries AND a label index scanned from the content
— for notation and label consistency) and all media of the course — as a
course-wide COURSE CONTEXT at the very start (services/llm_context.tutor_course_context,
KV-cache friendly); the instruction is at the very end.
It returns a JSON object with a subset of the requested keys
(omitted key = the field stays unchanged) — for local changes
to existing content, "content_edits" (list of partial
edit objects) may be returned instead of "content".

Format rules and edits specification come as template variables from
prompts/markdown_manual.py ({{ markdown_manual }} = SCRIPT_MARKDOWN_MANUAL,
{{ edits_spec }} = SCRIPT_CONTENT_EDITS_SPEC) — passed in .render().
"""

SCRIPT_SECTION_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced professor. Your job is to create a chapter of a
lecture script or to modify/improve existing fields of a chapter.
COURSE, TOPIC / TUTOR'S INSTRUCTION and the ALLOWED FIELDS
are at the very bottom under "TASK". The chapter being edited may appear in the COURSE CONTEXT
in its previous version — the EXISTING CONTENT further below is authoritative.

ALLOWED FIELDS — respond with a valid JSON object. ONLY the keys named under "TASK" are allowed — any other key is IGNORED by the system.
Every key in the list is OPTIONAL: If the instruction does NOT concern a field's content and the field already has content, simply OMIT the key — the existing value then stays unchanged. If the field is to be changed, return the updated value. For fields WITHOUT existing content, the key is MANDATORY.
{% if current_content and '"content"' in generate_list %}
Additionally: For purely local changes to existing content, the key "content" may be replaced by "content_edits" (format see below, "Partial editing").
{% endif %}

Possible keys and their meaning:
- "title": Short, concise chapter title WITHOUT a number (e.g. "Recursion" — the chapter number is displayed automatically)
- "content": Complete Markdown content of the chapter
{% if current_content and '"content"' in generate_list %}
- "content_edits": ONLY as an alternative to "content" (never both together in one response), if the instruction only requires local changes to the existing content — a list of partial edit objects (format see below, "Partial editing")
{% endif %}
- "summary": Internal summary of the chapter in 3-6 sentences: central terms, notation used (symbols, conventions), important definitions/theorems. NO label list — the chapter's labels are determined automatically from the content. It ONLY serves internal consistency between the chapters and is NOT shown to students.

No further keys, no additional text, no code blocks (```json ... ```).
JSON escaping: Every backslash in the text must be doubled in the JSON string, including in LaTeX. Correct: "$\\\\theta = \\\\frac{1}{2}$", "$$A \\\\rightarrow B$$", dollar sign without LaTeX: "\\\\$". Wrong: "$\\theta$" (JSON reads \\t as a tab, \\theta becomes "heta").
Rules:
- Return ONLY keys from the "ALLOWED FIELDS" list — output for any other field is ignored by the system and must be avoided.
- The chapter is pure lecture content: NO exercises, no exercise lists and no exercise phrasings (e.g. "Determine …", "Show …", "Prove …") — exercises are maintained separately in the course and do NOT belong in the script.
- If content already exists for a requested field (see below), revise/improve it according to the instruction — do not redesign the chapter without reason, but keep the structure unless the instruction specifies otherwise.{% if current_content and '"content"' in generate_list %} For local changes to existing content, use the "Partial editing" mechanism ("content_edits") so that the rest of the content is guaranteed to stay unchanged.{% endif %}
- If a field has NO content, the corresponding key is MANDATORY — create the content from scratch to fit the topic.
- The "summary" is OPTIONAL like the other fields: only update it if the instruction directly concerns it or if the change affects central terms, notation or definitions/theorems — omit it for small, local changes (the existing value stays).
- The content is Markdown for a lecture script: textbook-like, precise and structured presentation (definitions, theorems, proof sketches, examples, exercise hints) at university level.

FORMAT (adhere strictly):
{{ markdown_manual }}

- Media: Be sure to keep /media/ references already present in the existing content. In addition, you MAY embed media from the media list in the COURSE CONTEXT (preferably those WITHOUT the note "already used in the script") if they really fit the chapter's content (max. 1-2 per chapter) — use exactly the given /media/ path. Do NOT invent any other media paths.
- ALWAYS also reference an embedded medium in the running text via its @fig: label (not just embed it, but e.g. "as shown in @fig:entropy") so that the figure is numbered and linked.
- Tasks: You CAN embed suitable exercises from the COURSE EXERCISES list in the COURSE CONTEXT in the chapter — e.g. directly after the matching explanation or at the end of the chapter (max. 1-2 per chapter). To do so, write @task:{id} as a SEPARATE LINE (a task box with the students' progress is then rendered). For multiple-choice tasks (type mc), alternatively @task_mc:{id} as a SEPARATE LINE → the MC questions can be answered directly in the script; for applet tasks (type applet) analogously @task_applet:{id} → the applet can be solved directly in the script. Use ONLY IDs from this list — other IDs appear to students as a broken reference (❓).
  IMPORTANT: @task:{id} is NOT code — write it as normal running text, NEVER put it in backticks (`...`) or code blocks (``` ... ```), otherwise the task box will NOT be rendered. Correct: "Practise this with @task:5" — Wrong: "Practise this with `@task:5`".
- The content should be readable on its own (short introduction, relation to the topic), but restrict itself to the chapter.
- Keep notation, conventions and terminology consistent with the other chapters (e.g. same symbols for same quantities) where sensible. You may use labels of the other chapters (COURSE CONTEXT, "Labeled objects") via @-reference, but NOT assign them anew (except the labels of the edited chapter itself — those are kept).
- References: Cite with @cite:key (in running text: @citet:key or @citep:key) — NO curly braces around the key — only if a statement actually goes back to a source from the COURSE BIBLIOGRAPHY in the COURSE CONTEXT. ONLY use keys actually listed, do NOT invent any.

{% if current_title %}

EXISTING TITLE:
{{ current_title }}
{% endif %}
{% if current_content %}

EXISTING CONTENT:
{{ current_content }}
{% endif %}
{% if current_content and '"content"' in generate_list %}

PARTIAL EDITING ("content_edits") — for local changes to the existing content:
If the instruction only requires LOCAL changes to the existing content (e.g. adding an example, correcting a formula or a sentence, rephrasing a section, deleting a section), return the key "content_edits" with a LIST of edit objects INSTEAD of "content". The rest of the content stays unchanged — so nothing elsewhere can be accidentally changed or lost.
Keep using "content" (full text) for: chapters without existing content and for global revisions (e.g. redesign, restructuring, "make it shorter").
Exactly ONE of the keys "content" or "content_edits" may appear in the response — never both.
{{ edits_spec }}
{% endif %}

==========
TASK:
COURSE: {{ course_name }}
ALLOWED FIELDS: {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""
