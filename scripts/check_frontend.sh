#!/usr/bin/env bash
# Быстрая проверка фронтенда без Docker: синтаксис ES-модулей и запрещённые конструкции
# (те же правила, что в backend/tests/test_frontend_static.py).
set -uo pipefail
FRONTEND_DIR="${FRONTEND_DIR:-$(dirname "$0")/../frontend}"
cd "$FRONTEND_DIR" || exit 1
fail=0
err_file="$(mktemp)"
trap 'rm -f "$err_file"' EXIT

while IFS= read -r f; do
  node --input-type=module --check < "$f" 2>"$err_file" || { echo "SYNTAX: $f"; cat "$err_file"; fail=1; }
done < <(find . -name '*.js')

python3 - <<'PY' || fail=1
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

BANNED_SUBSTRINGS = (
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "document.cookie",
    "Math.random",
    "outerHTML",
    "insertAdjacentHTML",
    "document.write",
    "eval(",
    "new Function",
)
INNERHTML_RE = re.compile(r"innerHTML\s*\+?=")
SET_STYLE_RE = re.compile(r"""setAttribute\s*\(\s*["']style["']""", re.IGNORECASE)
EXTERNAL_REF_RE = re.compile(r"""^\s*https?://""", re.IGNORECASE)


class SafetyHTMLParser(HTMLParser):
    def __init__(self, rel: str, problems: list[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.rel = rel
        self.problems = problems

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs if k}
        if t == "style":
            self.problems.append(f"{self.rel}: тег <style>")
        if t == "script":
            src = attr_map.get("src")
            if src is None or src.strip() == "":
                self.problems.append(f"{self.rel}: инлайн <script>")
        for key, value in attr_map.items():
            if key.startswith("on"):
                self.problems.append(f"{self.rel}: on*-атрибут {key}")
            if key == "style":
                self.problems.append(f"{self.rel}: атрибут style=")
            if key in ("src", "href") and value and EXTERNAL_REF_RE.search(value):
                self.problems.append(f"{self.rel}: внешний {key}=")

    handle_startendtag = handle_starttag


problems: list[str] = []
for path in sorted(Path(".").rglob("*")):
    if not path.is_file() or path.suffix not in (".js", ".html"):
        continue
    rel = path.as_posix()
    source = path.read_text(encoding="utf-8")
    for banned in BANNED_SUBSTRINGS:
        if banned in source:
            problems.append(f"{rel}: запрещённый вызов {banned}")
    if INNERHTML_RE.search(source):
        problems.append(f"{rel}: innerHTML=/+=")
    if SET_STYLE_RE.search(source):
        problems.append(f"{rel}: setAttribute(style)")
    if path.suffix == ".html":
        parser = SafetyHTMLParser(rel, problems)
        parser.feed(source)
        parser.close()

if problems:
    print("\n".join(problems))
    sys.exit(1)
PY

(( fail == 0 )) && echo "frontend check: OK"
exit $fail
