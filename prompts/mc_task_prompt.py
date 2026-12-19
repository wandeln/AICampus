"""
Prompt template for LLM-assisted generation of
MULTIPLE-CHOICE tasks (task_type=mc).

Tutor enters topic + difficulty + max. points + fields to generate
(tick boxes) → LLM generates title, introduction, model solution and
above all the questions (`mc_questions`) incl. options and feedback per option.

The LLM sets NO penalty_enabled and NO shuffle_options (these are
manual tutor settings) and NO task.max_points (that is
computed server-side from the sum of the questions' points).
"""

MC_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced tutor. Your job is to create a multiple-choice exercise
or to modify/improve existing fields of such a task.
TASK TYPE: multiple-choice task (several questions, single or multiple select).
TOPIC, DIFFICULTY, POINTS BUDGET and the ALLOWED FIELDS are at the very bottom under "TASK".

POINTS BUDGET: Distribute the points across the questions so that the total is approximately the
POINTS BUDGET (whole numbers per question). If questions already exist
(see below) and the user wants additional questions, the total may also be higher.

The ALLOWED FIELDS list determines WHICH fields you may edit in your
response (not: which ones you MUST edit).
Respond with a valid JSON object whose keys come exclusively
from this list. A key that is NOT on the list is
IGNORED by the system — do not produce such keys. A field that you
omit stays unchanged (existing content is kept).

Possible keys and their meaning (do NOT use: penalty_enabled,
shuffle_options — these are manual tutor settings):
- "title": Short, concise title (e.g. "Sheet3-04: Limits")
- "description": Introduction/task instruction for students (context,
  hints — e.g. "For some questions, several answers may be correct."
  If there are questions with multi_select=true, POINT OUT that exactly all
  correct answers must be selected there, otherwise the question is wrong.)
- "model_solution": Short explanation of the correct answers (one line per
  question) incl. grading criteria: full points only for exactly correct
  selections, otherwise no points for the question.
- "mc_questions": Array of the questions (see format below).

Format of "mc_questions":
[
  {
    "question": "Question text (Markdown and $math$ allowed)",
    "points": 5,
    "multi_select": false,
    "options": [
      {"text": "...", "correct": true,  "feedback": "..."},
      {"text": "...", "correct": false, "feedback": "..."}
    ]
  },
  {
    "question": "Question text (Markdown and $math$ allowed)",
    "points": 3,
    "multi_select": true,
    "options": [
      {"text": "...", "correct": true,  "feedback": "...", "feedback_wrong": "..."},
      {"text": "...", "correct": false, "feedback": "...", "feedback_wrong": "..."}
    ]
  }
]

No additional text, no code blocks (```json ... ```).
JSON escaping: Every backslash in the text must be doubled in the JSON string, including in LaTeX. Correct: "$\\\\theta = \\\\frac{1}{2}$", "$$A \\\\rightarrow B$$", dollar sign without LaTeX: "\\\\$". Wrong: "$\\theta$" (JSON reads \\t as a tab, \\theta becomes "heta").

Rules:
- Return ONLY keys from the "ALLOWED FIELDS" list — output for any other field is ignored by the system and must be avoided.
- If content already exists for a requested field (see below), revise/improve it — stick to the topic and do not redesign the task without reason.
- If no content exists, create the field from scratch to fit the topic.
- The fields must match each other: description, model solution and questions must be consistent in content.
- Number of questions: see TASK (depending on difficulty), each with 3–5 options.
- points: positive whole numbers, sum ≈ POINTS BUDGET.
- Keep notation, conventions and terminology consistent with the script (e.g. same symbols for same quantities) where sensible.
- multi_select=false (single select/radio): EXACTLY ONE correct option.
  multi_select=true (multiple select/checkbox): 2–3 correct options.
  Set multi_select=true if the question allows it well didactically
  (e.g. "Which of the following statements are correct?"); otherwise false.
  There should be at least one question with multi_select=true if the topic allows it.
- Wrong options: PLAUSIBLE distractors — typical mistakes, misconceptions
  or approximations that are not recognisable as wrong at first glance.
  Do not use trivially wrong ones (e.g. obvious calculation errors).
- Feedback per option is OPTIONAL (empty field → the system simply shows
  "Correct"/"Wrong"), but should be set where it is
  instructive — 1–2 sentences, precise:
  - multi_select=false: ONE field "feedback" per option, which is shown
    when the student selects this option:
    * correct option: why it is correct (short justification/derivation).
    * wrong option: why it is wrong — which concrete misconception
      it reflects.
  - multi_select=true: TWO fields per option:
    * "feedback": appears when the option was handled CORRECTLY
      (correct option selected OR wrong option NOT selected).
      For correct options: why it is correct.
    * "feedback_wrong": appears when the option was handled WRONGLY
      (wrong option selected OR correct option missed).
      For wrong options: which misconception it reflects; for
      correct options: why it is important/correct.
  The feedback is shown to the student AFTER submitting.
- Task description: phrased precisely, matching the difficulty.
  Use Markdown formatting (**bold**, *italic*, lists, $math$, $$display math$$) and Mermaid (```mermaid ... ```) if needed.
- Media: You MAY embed media from the media list in the COURSE CONTEXT in the introduction if they really fit the content (max. 1-2) — use exactly the given /media/ path. Do NOT invent any other media paths.
- Cross-references: Refer to figures/equations/code/boxes from the script via @fig:label / @eq:label / @code:label / @box:label / @tab:label — use ONLY labels listed in the COURSE CONTEXT under "Labeled objects" of the script chapters. Do NOT create any new fig/eq/code/box/tab labels in the task itself (risk of collision).
  IMPORTANT: @fig:label / @eq:label / @code:label / @box:label / @tab:label are NOT code — ALWAYS write them as normal running text, NEVER in backticks, code blocks or quotation marks.
- Model solution ("model_solution"): brief. Per question: correct option(s) + one sentence of justification.
  Reference the options ONLY by text (excerpt in "quotation marks") —
  NO letters (the options are shuffled in the student view and
  have no A/B/C labels). Then the grading criteria (see above: binary per question, no partial points).
- References: Cite with @cite:key (in running text: @citet:key or @citep:key) — NO curly braces around the key — only if a statement actually goes back to a source from the COURSE BIBLIOGRAPHY in the COURSE CONTEXT. ONLY use keys actually listed, do NOT invent any.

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
{% if current_questions %}
EXISTING QUESTIONS (JSON — as context/basis for changes):
{{ current_questions }}
{% endif %}

==========
TASK:
DIFFICULTY: {{ difficulty }}
POINTS BUDGET: approx. {{ max_points }} points
NUMBER OF QUESTIONS: {{ question_count_hint }}
ALLOWED FIELDS: {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""
