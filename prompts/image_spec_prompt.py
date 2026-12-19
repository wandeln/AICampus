"""
Prompt for the LLM generation of image specs.

Format since 2026-09-18: the LLM returns a complete DOCKERFILE as a
draft (no YAML). The spec name is given (UI field) and stored
separately in the DB — the Dockerfile contains no name.
Conventions are defined ONLY in the prompt (no server-side post-processing
of the output); the backend validates (FROM, no COPY/ADD) and
the tutor/prof confirms the draft before the build.
"""

IMAGE_SPEC_PROMPT_TEMPLATE = """\
You are an expert in Docker images and programming environments (Python/ML, C++, assembler, servers) for university courses.

{% if current_dockerfile %}
Task: You are to modify the EXISTING Dockerfile (below).
Change request: {{ description }}

Rules for the modification:
- CHANGE ONLY what the change request requires — FROM, WORKDIR and all
  other instructions that are not affected stay unchanged.
- At the end, output the COMPLETE, updated Dockerfile.

Existing Dockerfile:
```dockerfile
{{ current_dockerfile }}
```
{% else %}
Task: From the description below, create a complete DOCKERFILE for
a programming environment in which students solve their tasks in
Docker containers.

Description of the desired environment:
{{ description }}
{% endif %}
{% if name %}
Note: The name of the image spec is given (`{{ name }}`) and is
stored separately — the Dockerfile itself contains NO name.
{% endif %}

Rules for the Dockerfile:
1. Output ONLY the one complete Dockerfile — without a code fence (```), without
   explanations before or after it.
2. The FIRST instruction must be `FROM` with a PUBLIC standard
   base image (e.g. python:3.11-slim, debian:bookworm-slim,
   ubuntu:22.04, gcc:12) — never a private or aicampus/* image.
3. NO COPY or ADD instructions (the build context is empty).
4. Keep the Dockerfile MINIMAL — only packages that are really needed
   for the description. Pin versions where stability matters.
5. Python packages: one `RUN pip install --no-cache-dir <package …>` layer
   (with ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 before it, if Python base).
6. Debian/apt packages: a single layer
   `RUN apt-get update && apt-get install -y --no-install-recommends <packages …> && rm -rf /var/lib/apt/lists/*`
   (with ENV DEBIAN_FRONTEND=noninteractive before it).
7. At the end: `WORKDIR /workspace`.
8. No GPU/CUDA-specific packages unless the description explicitly
   requires them (the CUDA runtime usually comes from the host or with the
   PyTorch wheels from PyPI).

Now output the Dockerfile:
"""
