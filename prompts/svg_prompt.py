"""
Prompt template for the LLM-assisted generation/modification of SVG applets
(vector graphics for course platforms — static or animated via
SMIL/CSS @keyframes).

The LLM creates a raw SVG document (no HTML wrapper!) and answers
as a JSON object with a subset of the requested keys
("media" OR "media_edits", "title", "description") — omitted
keys = the field stays unchanged. ("media_edits" = local
replace_span edits on the existing SVG, applied server-side.)

SVGs are embedded via <img> (no JS, no sandbox iframe needed) —
interactive elements (sliders, buttons, …) are NOT possible; HTML applets
exist for that (format switch possible in the Applet Studio).

Optionally a reference image (medium from the course media library or
uploaded/drawn) is passed as a multimodal attachment — the LLM uses
it as a basis (faithful vector reproduction).
"""

SVG_PROMPT_TEMPLATE = """\
You are an expert in technical illustration and vector graphics for
teaching purposes. You create (or revise) an SVG for a course platform.

REQUEST:
{{ prompt }}

ALLOWED FIELDS — answer with a valid JSON object. ONLY these keys are allowed — any other key is IGNORED by the system:
{{ generate_list }}
Every key in the list is OPTIONAL: If the instruction does NOT affect a field's content and the field already has content, simply OMIT the key — the existing value then stays unchanged. If the field is to be changed, provide the updated value. For fields WITHOUT existing content the key is MANDATORY.
{% if existing_media and '"media"' in generate_list %}
Also: For purely local changes to the existing code, the key "media" may be replaced by "media_edits" (format see below).
{% endif %}
{% if existing_media %}

EXISTING SVG — revise it according to the request (keep working parts,
do not redesign without reason):
```svg
{{ existing_media }}
```
{% endif %}
{% if has_image %}

REFERENCE IMAGE:
An image has been attached (medium from the course media library or
uploaded/drawn). Reproduce its content (figure, diagram, circuit,
geometry, formulas, …) faithfully as a VECTOR graphic in the SVG — labels,
units, structure and colors as depicted. Do NOT invent anything that
is not visible.
{% endif %}
{% if current_title %}

EXISTING TITLE:
{{ current_title }}
{% endif %}
{% if current_description %}

EXISTING DESCRIPTION:
{{ current_description }}
{% endif %}
The SVG is embedded via <img> (no JavaScript, no sandbox context).
THEREFORE adhere STRICTLY to these rules:

SVG structure:
- Deliver ONE single, complete <svg> root (no HTML wrapper, no XML declaration): <svg xmlns="http://www.w3.org/2000/svg" viewBox="…">…</svg>.
- viewBox is MANDATORY; set width/height in px (optional), layout scale-proof via the aspect ratio (default preserveAspectRatio="xMidYMid meet" is sufficient).
- NO <script>, NO foreignObject, NO event handlers (on* attributes), NO external resources: no URLs (http/https/data:) in href/src, no @import, no url(http…) in styles.
- <style> blocks are allowed (CSS inside the SVG), but only with built-in rules — no external refs, no url() to files.

Animation (on request, otherwise static):
- Only SMIL (<animate>, <animateTransform>, <animateMotion>) OR CSS @keyframes in the <style> block — both run in <img>.
- SMIL: begin="0s", sensible duration/iterations (e.g. repeatCount="indefinite" only for continuous loops), do NOT use begin on mouse events (begin="click") — interaction is not possible in <img>.
- CSS @keyframes: bind animation in <style> to classes/IDs, no JS-driven class toggling possible.

Mathematical formulas:
- As <text>/<tspan> in cleanly typeset mathematical notation (Unicode symbols: ∑ ∫ √ π ≈ ± θ Δ λ …; exponents/subscripts via <tspan baseline-shift="super|sub"> or a smaller font).
- No LaTeX engine in plain SVG — formulas must be well readable as text/symbols; build complex fractions/sums from elements (rectangles, lines, <text>).

Design:
- Textbook quality: precise geometry, clear labels, clean axes/legends for diagrams, consistent coloring (max. 4–5 colors), well readable typography (font-family: system-ui, sans-serif; axes 12–14 px).
- SPACE-SAVING and responsive: no fixed white card frame with large padding; the content fills the viewBox. Give important elements their own background if needed, in case the embedding sits on light/dark backgrounds.
- Axes/ticks/gridlines subtle (gray, thin lines); data points/areas in strong, high-contrast colors.
- Grouping with <g> + IDs/classes for meaningful building blocks (makes later changes via media_edits easier).

Answer:
Answer ONLY with a valid JSON object (no code blocks, no additional text). ONLY the keys listed under "ALLOWED FIELDS" are allowed — any other key is IGNORED by the system:
{% if '"title"' in generate_list %}- "title": Short, meaningful title for the graphic (max. 8 words).
{% endif %}{% if '"description"' in generate_list %}- "description": Short description (2-4 sentences) of what the graphic shows and which teaching content it fits.
{% endif %}{% if '"media"' in generate_list %}- "media" OR "media_edits" (exactly one of them):
  - "media": The complete SVG file as a string (only the <svg> root, without HTML wrapper). Use this key for NEW graphics and for larger revisions.
  - "media_edits": Only for EXISTING graphics and SMALL, local changes — a list of edit objects of the form {"op": "replace_span", "old": "<exact text that occurs EXACTLY ONCE in the existing SVG>", "new": "<replacement>"}. Use the shortest possible unique snippets for "old" (a single line or a short fragment, never the whole document).
Make sure "media" and the edit strings use correct JSON escaping (especially quotes and newlines).
{% endif %}"""
