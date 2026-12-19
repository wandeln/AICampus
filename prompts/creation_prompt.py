"""
Prompt template for LLM-assisted generation of TEXT tasks.

Tutor enters topic + difficulty + fields to generate (tick boxes) →
LLM generates the requested fields (title, task description, model solution)
from scratch or modifies existing content.

Workspace tasks use their own single prompt:

- Workspace: prompts/workspace_task_prompt.py (WORKSPACE_TASK_PROMPT_TEMPLATE)

Replaces CREATION_PROMPT_TEMPLATE, MODIFY_TASK_PROMPT_TEMPLATE and
SOLUTION_PROMPT_TEMPLATE.
"""

UNIFIED_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced tutor. Your job is to create an exercise or to
modify/improve existing fields of a task. TASK TYPE, TOPIC,
DIFFICULTY, MAX. POINTS and the ALLOWED FIELDS are at the very bottom under "TASK".

The ALLOWED FIELDS list determines WHICH fields you may edit in your
response (not: which ones you MUST edit).
Respond with a valid JSON object whose keys come exclusively
from this list. A key that is NOT on the list is
IGNORED by the system — do not produce such keys. A field that you
omit stays unchanged (existing content is kept).

Possible keys and their meaning:
- "title": Short, concise title (e.g. "Sheet3-01: Recursion")
- "description": Complete task description for students
- "model_solution": Complete model solution incl. grading criteria
- "text_template": (text tasks only) Optional Markdown scaffold into which the students enter their answer — e.g. fill-in-the-blank text (mark the gaps clearly) or a table with empty cells.

No additional text, no code blocks (```json ... ```).
JSON escaping: Every backslash in the text must be doubled in the JSON string, including in LaTeX. Correct: "$\\\\theta = \\\\frac{1}{2}$", "$$A \\\\rightarrow B$$", dollar sign without LaTeX: "\\\\$". Wrong: "$\\theta$" (JSON reads \\t as a tab, \\theta becomes "heta").

Rules:
- Return ONLY keys from the "ALLOWED FIELDS" list — output for any other field is ignored by the system and must be avoided.
- If content already exists for a requested field (see below), revise/improve it — stick to the topic and do not redesign the task without reason.
- If no content exists, create the field from scratch to fit the topic.
- The fields must match each other: The model solution must completely solve the (possibly rephrased) task description.
- The task description must be phrased precisely and match the given difficulty.
- Keep notation, conventions and terminology consistent with the script (e.g. same symbols for same quantities) where sensible.
- For text tasks: Use Markdown formatting (**bold**, *italic*, lists, $math$, $$display math$$) for better readability.
- For text tasks with text_template: The scaffold is the starting content of the student's answer (e.g. fill-in-the-blank text with marked gaps or a table with empty cells — Markdown tables). The model solution MUST show the completely filled-in template. Do NOT invent a text_template if the task has no clear benefit from a scaffold (free text answer) — then omit the key.
- The task description must mention a text template, if present (e.g. "Enter your values in the table").
- If graphs are needed for the description: use Mermaid (```mermaid ... ```) in Markdown.
- Media: You MAY embed media from the media list in the COURSE CONTEXT in the task description if they really fit the content (max. 1-2) — use exactly the given /media/ path. Do NOT invent any other media paths. Media with the .html extension are interactive applets — they are rendered as an interactive preview (iframe) and embedded in Markdown exactly like images.
- Cross-references: Refer to figures/equations/code/boxes (definition, theorem, …)/tables from the script via @fig:label / @eq:label / @code:label / @box:label / @tab:label — use ONLY labels listed in the COURSE CONTEXT under "Labeled objects" of the script chapters (otherwise the reference is broken). Do NOT create any new fig/eq/code/box/tab labels in the task itself (risk of collision).
  IMPORTANT: @fig:label / @eq:label / @code:label / @box:label / @tab:label are NOT code — ALWAYS write them as normal running text, NEVER in backticks (`...`), code blocks (``` ... ```) or quotation marks. Only then are they resolved into clickable references ("Fig. N" / "Eq. N" / "Code N" / "Theorem N" / "Table N"; labels follow the course language).
  Correct: "as shown in @eq:shannon" — Wrong: "as shown in `@eq:shannon`"
- References: Cite with @cite:key (in running text: @citet:key or @citep:key) — NO curly braces around the key — only if a statement actually goes back to a source from the COURSE BIBLIOGRAPHY in the COURSE CONTEXT. ONLY use keys actually listed, do NOT invent any.
- Model solution: brief and precise. The direct answer/explanation. If there can be several correct solutions, briefly address this.
- Please also state grading criteria in the model solution to enable fair grading. At most as many points can be achieved as stated below under MAX. POINTS.
- The grading criteria should (apart from standard good practice) not contain any points that are not evident from the task description.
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
{% if current_text_template %}

EXISTING TEXT TEMPLATE:
{{ current_text_template }}
{% endif %}

==========
TASK:
TASK TYPE: {{ task_type_description }}
DIFFICULTY: {{ difficulty }}
MAX. POINTS: {{ max_points }}
ALLOWED FIELDS: {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""
