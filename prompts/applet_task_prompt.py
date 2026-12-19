"""
Prompt template for applet tasks (single prompt, analogous to MC/workspace):
ONE LLM call creates/modifies the task (title, task description, model solution,
applet parameters) AND the associated applet (title, description, HTML code)
— so that task, grading criteria and the check inside the applet match.
The version histories of task and applet stay separate (frontend).

Technical/design rules + task mode of the applet: APPLET_RULES
(prompts/applet_prompt.py, shared with the Applet Studio).
"""

from prompts.applet_prompt import APPLET_RULES

APPLET_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
You are an experienced tutor and expert in interactive teaching applets. You
create or revise an APPLET TASK. TOPIC, DIFFICULTY,
MAX. POINTS and the ALLOWED FIELDS are at the very bottom under "ASSIGNMENT".

How an applet task works:
- Students solve the task directly IN the applet. The applet is automatically
  shown on the task page below the task description, grades
  itself and submits points + feedback (TASK MODE).
- The TASK consists of: "title", "description" (task description),
  "model_solution" (model solution) and "applet_params" (hash parameters).
- The APPLET is a separate medium: "applet_title", "applet_description"
  and the HTML code ("applet_code").
- Task and applet must match exactly: what the task description
  asks for and the model solution grades is shown by the applet and checked
  automatically.

The list ALLOWED FIELDS determines WHICH fields you may edit
(not: which you MUST edit). Deliver a valid JSON object whose
keys come exclusively from this list — other keys are
IGNORED. An omitted field stays unchanged. For a field WITHOUT
existing content the key is MANDATORY.

Rules:
- Grading ONLY via automatically checkable results: numeric/choice inputs,
  matchings, click/drag interactions, game or simulation results.
  NO free-text justifications or essays — the applet cannot grade them.
- Keep the applet focused: one clear task (or a few rounds/subtasks),
  easy to operate — rather simple and robust than overloaded.
- Task description: SHORT (1–3 sentences: goal/context); operation and grading
  are explained by the applet itself. Do NOT embed media/applets in the task
  description (not even from the media list in the COURSE CONTEXT) — the task's
  applet is shown automatically.
- Model solution: concise solution path + grading criteria (max. MAX. POINTS)
  that correspond exactly to the grading in the applet.
- If content already exists for a field (see below), revise it according to the
  instruction — keep working parts, do not redesign without reason.
- Keep notation and terminology consistent with the script where sensible.
- Markdown (**bold**, lists, $math$, $$display math$$) in task description and
  model solution. Make sure to use correct JSON escaping, especially backslashes
  (e.g. $\\\\text{...}$) and quotes.
- Cross-references (@fig:/@eq:/@code:/@box:/@tab:label, as normal running text, NEVER in
  backticks) and citations (@cite:key) only with labels/keys listed in the COURSE CONTEXT.
{% if applet_code %}

EXISTING APPLET{% if '"applet_code"' not in generate_list %} (the code will NOT be changed — the task fields must fit exactly this applet){% endif %}:
Title: {{ applet_title or "(empty)" }}
Description: {{ applet_description or "(empty)" }}
```html
{{ applet_code }}
```
{% elif '"applet_code"' in generate_list %}

There is NO applet yet — create it NEW to fit the task ("applet_code" is mandatory).
{% endif %}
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
{% if current_params %}

EXISTING APPLET PARAMETERS: {{ current_params }}
{% endif %}
{% if '"applet_code"' in generate_list %}

RULES FOR THE APPLET CODE:
""" + APPLET_RULES + """
{% endif %}

Answer:
Answer ONLY with a valid JSON object (no code blocks, no
additional text) with keys from ALLOWED FIELDS, in this order:
{% if '"applet_code"' in generate_list %}- "applet_code" OR "applet_code_edits" (exactly one of them):
  - "applet_code": The complete HTML file of the applet as a string (incl. <!DOCTYPE html>) — for NEW applets and larger revisions.
  - "applet_code_edits": Only for an EXISTING applet and SMALL, local changes — list of {"op": "replace_span", "old": "<exact text that occurs EXACTLY ONCE in the existing HTML>", "new": "<replacement>"}; "old" as short and unique as possible.
{% endif %}{% if '"applet_title"' in generate_list %}- "applet_title": Short title of the applet (max. 8 words).
{% endif %}{% if '"applet_description"' in generate_list %}- "applet_description": 2–4 sentences: what the applet shows and checks, grading, supported parameters (name, values, default).
{% endif %}{% if '"applet_params"' in generate_list %}- "applet_params": Hash parameters without leading #, e.g. "level=2&n=4" — only parameters the applet supports; empty string = defaults.
{% endif %}{% if '"model_solution"' in generate_list %}- "model_solution": Solution path + grading criteria (Markdown).
{% endif %}{% if '"description"' in generate_list %}- "description": Short task description (1–3 sentences, Markdown).
{% endif %}{% if '"title"' in generate_list %}- "title": Short, concise title of the task.
{% endif %}

==========
ASSIGNMENT:
TASK TYPE: Applet task
DIFFICULTY: {{ difficulty }}
MAX. POINTS: {{ max_points }}
ALLOWED FIELDS: {{ generate_list }}
TOPIC / TUTOR'S INSTRUCTION:
{{ topic }}
"""
