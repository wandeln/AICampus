"""
Prompt templates for course performance reports.

Used by the LLM to create a detailed Markdown report about the
students' performance on the filtered tasks.

Uses __PLACEHOLDER__ syntax instead of {} to avoid conflicts with curly
braces in the prompt text.
"""

COURSE_REPORT_PROMPT_TEMPLATE = """\
You are an experienced LLM creating a detailed course report as a lecturer.

COURSE NAME: __COURSE_NAME__

YOUR TASK:
Analyse the data below and create a structured report in
Markdown format. Answer the following questions:

1. **Overall Performance** — How is the course doing overall on the selected tasks?
2. **Tasks that went well** — Which tasks went well? Which ones caused problems?
3. **Hints / Tips** — For which tasks did students need hints?
4. **Time / Attempts** — For which tasks did students need a lot of time or attempts?
5. **Student assessment** — Who is doing well? Who needs help? Who has dropped out?
6. **Lecture recommendations** — Which topics should be covered again in the lecture? How should they be explained?
7. **Additional exercises** — On which topics should further exercises be created?

TASKS:
__TASKS_DATA__

STUDENT DATA:
__STUDENTS_DATA__

EXPECTED REPORT FORMAT (Markdown):

# Course report: __COURSE_NAME__

## Overall Performance

(Summary assessment)

## Task analysis

### Tasks that went well

(Which tasks, why)

### Problematic tasks

(Which tasks, which problems, which hints were needed)

### Time and attempt statistics

(Which tasks required a lot of time/attempts)

## Student assessment

### Doing well

(List of high-performing students)

### Need support

(List of students who need help)

### Dropped out / No submissions

(List of inactive students)

## Recommendations for the lecture

(Topics for revision, suggestions for explanations)

## Recommendation for additional exercises

(Topics on which additional tasks would be useful)

GUIDELINES:
- Write in the output language, professionally and constructively
- Use Markdown formatting (**bold**, - lists, ## headings, tables)
- Refer to concrete data from the information below
- Be honest and direct — no empty phrases
- If a student has no submissions, mention that explicitly
- Use ```code``` blocks only for code examples
"""

STUDENT_REPORT_PROMPT_TEMPLATE = """\
You are a friendly, didactically experienced LLM creating a personal performance report for a student.

COURSE NAME: __COURSE_NAME__

YOUR TASK:
Analyse the data below and create a structured report in
Markdown format that helps the student understand and improve their performance.
Answer the following questions:

1. **Overall Performance** — How is the student doing overall on the selected tasks?
2. **Tasks that went well** — On which tasks did the student do well? What worked?
3. **Problematic tasks** — On which tasks did the student have difficulties? What were the mistakes?
4. **Topics to revisit** — Which topics should the student take a closer look at again?
5. **Tips & explanations** — Which concrete tips and explanations help the student improve their performance immediately?
6. **Learning strategy** — Which learning strategy is recommended based on the data?

TASKS:
__TASKS_DATA__

YOUR PERSONAL DATA:
__STUDENT_DATA__

EXPECTED REPORT FORMAT (Markdown):

# My performance report: __COURSE_NAME__

## Overall Performance

(Summary assessment with concrete numbers)

## Task analysis

### Tasks that went well

(Which tasks, what worked, what was good)

### Problematic tasks

(Which tasks, which mistakes, what can be learned from them)

## Topics I should revisit

(List of topics with reasons why they are important)

## Tips & explanations for immediate improvement

(Concrete, actionable tips and short explanations)

## My learning strategy

(Personal recommendation for the further learning path)

GUIDELINES:
- Write in the output language, friendly and encouraging, but honest
- Address the student informally and directly ("you"; in German the "du" form: du, deine, deinem, etc.)
- Use Markdown formatting (**bold**, - lists, ## headings)
- Refer to concrete data from the information below
- Give concrete, actionable tips — no empty phrases
- Explain misconceptions briefly and understandably
- Use ```code``` blocks only for code examples or explanations
- Emphasise the learning effect rather than just the score
- If the student has no submissions, encourage them to submit
"""
