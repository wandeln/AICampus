"""
Prompt template for LLM-assisted generation/modification of
slide decks (lecture slides) of a course.

The LLM receives: at the very start the course-wide COURSE CONTEXT
(services/llm_context.tutor_course_context — KV-cache friendly: chapters with
label index, media, tasks, references), then rules, the script chapters with
(shortened) content, the existing deck and at the very end topic/instruction and
duration. Through the label index it knows the existing fig/eq/code/box/sec labels (so that the LLM reuses the same labels
for the same objects → same numbering as in the script
+ linking of the slide number to the script), the course media
(script and slide media may overlap) and the exercises.
It returns a JSON object with the keys "title", "content" and "summary"
(omitted key = the field stays unchanged) — for local
changes to existing content, "content_edits" (list of
partial edit objects) may be returned instead of "content".

Format rules and edits specification come as template variables from
prompts/markdown_manual.py ({{ markdown_manual }} = SLIDES_MARKDOWN_MANUAL,
{{ edits_spec }} = SLIDES_CONTENT_EDITS_SPEC) — passed in .render().
"""

SLIDES_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced professor. Your job is to create a slide deck (lecture slides) for a presentation or to modify/improve the existing deck.
COURSE, TOPIC / TUTOR'S INSTRUCTION, DURATION and the ALLOWED FIELDS are at the very bottom under "TASK".

Plan the number of slides to fit the DURATION (guideline: 1.5–2 minutes per content slide): first a title slide (with the directive "layout: center"), then possibly short slides with a section heading, then the content slides and finally a summary slide.

ALLOWED FIELDS — respond with a valid JSON object. ONLY the keys named under "TASK" are allowed — any other key is IGNORED by the system.
Every key in the list is OPTIONAL: If the instruction does NOT concern a field's content and the field already has content, simply OMIT the key — the existing value then stays unchanged. If the field is to be changed, return the updated value. For fields WITHOUT existing content, the key is MANDATORY.
{% if current_content and '"content"' in generate_list %}
Additionally: For purely local changes to existing content, the key "content" may be replaced by "content_edits" (format see below, "Partial editing").
{% endif %}

Possible keys and their meaning:
- "title": Short, concise deck title (e.g. "Chapter 3: Recursion" — WITHOUT slide numbers)
- "content": The COMPLETE slide deck in slide format (format see below)
{% if current_content and '"content"' in generate_list %}
- "content_edits": ONLY as an alternative to "content" (never both together in one response), if the instruction only requires local changes to the existing content — a list of partial edit objects (format see below, "Partial editing")
{% endif %}
- "summary": Internal summary of the deck in 2-5 sentences: central content, notation used, important definitions/theorems. NO label list — the deck's labels are determined automatically from the content. It ONLY serves internal consistency between the decks and is NOT shown to students.

No further keys, no additional text, no code blocks (```json ... ```).
JSON escaping: Every backslash in the text must be doubled in the JSON string, including in LaTeX. Correct: "$\\\\theta = \\\\frac{1}{2}$", "$$A \\\\rightarrow B$$", dollar sign without LaTeX: "\\\\$". Wrong: "$\\theta$" (JSON reads \\t as a tab, \\theta becomes "heta").

FORMAT OF THE SLIDE DECK ("content") — adhere strictly, otherwise the deck will be rejected:
{{ markdown_manual }}

Media (from the course's media library):
- You MAY embed media from the media list in the COURSE CONTEXT — use exactly the given /media/ path: ![Title](/media/…). Do NOT invent any other media paths.
- Media that also occur in the script (note "already used in the script") may be reused in the slides — reference them with the same @fig: label as in the script.
- ALWAYS also reference an embedded medium in the running text via its @fig: label (not just embed it, but e.g. "as shown in @fig:tree") so that the figure is numbered and linked.

Exercises (optional):
- You CAN embed suitable exercises from the COURSE EXERCISES list in the COURSE CONTEXT (e.g. a dedicated "Exercise" slide after the matching explanation or at the end of the deck) — max. 1–2 in the whole deck. To do so, write @task:{id} as a SEPARATE LINE (a task box is then rendered). For multiple-choice tasks (type mc) you can instead write @task_mc:{id} as a SEPARATE LINE → interactive poll directly on the slide (use a slide of its own for it); for applet tasks (type applet) analogously @task_applet:{id} → applet solvable directly on the slide. Use ONLY IDs from this list — other IDs appear as a broken reference (❓).
- IMPORTANT: @task:{id} is NOT code — write it as normal running text, NEVER put it in backticks (`...`) or code blocks (``` ... ```), otherwise the task box will NOT be rendered. Correct: "Practise this with @task:5" — Wrong: "Practise this with `@task:5`".

Rules:
- The deck is pure lecture slides: NO complete exercise phrasings in the slide text (only references @task:{id}, see above).
- The deck should be understandable on its own (title slide with course name, short context), but may refer to the script (e.g. "Details in the script, Sec. @sec:…").
- Keep notation, conventions and terminology consistent with the script where sensible (same symbols for same quantities).
- The "summary" is OPTIONAL like the other fields: only update it if the instruction directly concerns it or if the change affects central content, notation or definitions/theorems — omit it for small, local changes (the existing value stays).
- References: Cite with @cite:key (in running text: @citet:key or @citep:key) — NO curly braces around the key — only if a statement actually goes back to a source from the COURSE BIBLIOGRAPHY in the COURSE CONTEXT. ONLY use keys actually listed, do NOT invent any.

{% if chapters %}
SCRIPT CHAPTERS WITH CONTENT (shortened — you build the slides from these; their labels are in the COURSE CONTEXT under "Labeled objects" — reference/reuse the same objects with the SAME label):
{% for ch in chapters %}
### {{ ch.title }}
{{ ch.content }}
{% endfor %}
{% endif %}
{% if current_title %}

EXISTING TITLE:
{{ current_title }}
{% endif %}
{% if current_content %}

EXISTING CONTENT (the current slide deck):
{% if '"content"' in generate_list %}
The markers "%% Folie N %%" indicate the slide numbers (N = slide number) — they are NOT part of the deck content and must NEVER appear in the returned "content" or in "content_edits".
{% endif %}
{{ current_content }}

If an existing deck is present: revise/improve it according to the instruction — preserve the existing structure and the labels unless the instruction specifies otherwise; do not redesign the deck without reason.{% if '"content"' in generate_list %} For local changes, use the "Partial editing" mechanism ("content_edits") so that the other slides are guaranteed to stay unchanged.{% endif %}
{% endif %}
{% if current_content and '"content"' in generate_list %}

PARTIAL EDITING ("content_edits") — for local changes to the existing content:
If the instruction only requires LOCAL changes to the existing deck (e.g. correcting or extending a slide, inserting or deleting a slide, changing a few words on a slide), return the key "content_edits" with a LIST of edit objects INSTEAD of "content". The other slides stay unchanged — so nothing elsewhere can be accidentally changed or lost.
Keep using "content" (full text) for: decks without existing content and for global revisions (e.g. redesign, restructuring, "make it shorter", changes on many slides).
Exactly ONE of the keys "content" or "content_edits" may appear in the response — never both.
{{ edits_spec }}
{% endif %}

==========
TASK:
COURSE: {{ course_name }}
DURATION OF THE PRESENTATION: approx. {{ minutes }} minutes
ALLOWED FIELDS: {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""
