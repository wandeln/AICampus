#!/usr/bin/env python3
"""
i18n check: compares the translated strings in the code with the dictionaries.

Finds  _("…") in templates/JS  and  tr("…") in Python  and reports per language
(i18n/<lang>.json):
  - missing:  used in the code, but not translated
  - unused:   in the dictionary, but no longer used in the code

Usage:  python3 scripts/i18n_check.py   (exit code 1 if something is missing)
"""

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STR = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
# key = one string literal or several adjacent ones (Python: "a " "b")
CALL = re.compile(r"""(?<![\w.$])(?:_|_c|tr|tc|i18n\.tr|i18n\.tc|_msg|N_|i18n\.N_)\(\s*((?:""" + STR + r"""\s*)+)(?=[,)])""")
SOURCES = [("templates", "*.html"), ("static/js", "*.js"), ("api", "*.py"),
           ("services", "*.py"), ("prompts", "*.py"), (".", "main.py")]
EXCLUDE = {"services/i18n.py", "static/js/i18n.js"}  # only usage examples in comments


def used_keys() -> set[str]:
    keys = set()
    for folder, pattern in SOURCES:
        for path in (ROOT / folder).rglob(pattern) if folder != "." else [ROOT / pattern]:
            if str(path.relative_to(ROOT)) in EXCLUDE:
                continue
            for literal in CALL.findall(path.read_text(encoding="utf-8")):
                try:
                    keys.add("".join(ast.literal_eval(x) for x in re.findall(STR, literal)))
                except (ValueError, SyntaxError):
                    print(f"? {path.relative_to(ROOT)}: cannot parse {literal[:60]}")
    return keys


def main() -> int:
    keys = used_keys()
    missing_any = False
    for path in sorted((ROOT / "i18n").glob("*.json")):
        if path.stem == "en":
            continue
        d = {k for k in json.loads(path.read_text(encoding="utf-8")) if not k.startswith("_")}
        missing, unused = sorted(keys - d), sorted(d - keys)
        print(f"[{path.stem}] {len(keys)} keys, {len(missing)} missing, {len(unused)} unused")
        for k in missing:
            print(f"  missing: {k}")
        for k in unused:
            print(f"  unused:  {k}")
        missing_any |= bool(missing)
    return 1 if missing_any else 0


if __name__ == "__main__":
    sys.exit(main())
