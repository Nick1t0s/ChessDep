from html.parser import HTMLParser
import re
from pathlib import Path

from app.config import settings

_BANNED_SUBSTRINGS = (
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
_INNERHTML_RE = re.compile(r"innerHTML\s*\+?=")
_SET_STYLE_RE = re.compile(r"""setAttribute\s*\(\s*["']style["']""", re.IGNORECASE)
_EXTERNAL_REF_RE = re.compile(r"""^\s*https?://""", re.IGNORECASE)


class _SafetyHTMLParser(HTMLParser):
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
            if key in ("src", "href") and value and _EXTERNAL_REF_RE.search(value):
                self.problems.append(f"{self.rel}: внешний {key}=")

    handle_startendtag = handle_starttag


def scan_frontend_source(rel: str, source: str, suffix: str) -> list[str]:
    problems: list[str] = []
    for banned in _BANNED_SUBSTRINGS:
        if banned in source:
            problems.append(f"{rel}: запрещённый вызов {banned}")
    if _INNERHTML_RE.search(source):
        problems.append(f"{rel}: innerHTML=/+=")
    if _SET_STYLE_RE.search(source):
        problems.append(f"{rel}: setAttribute(style)")
    if suffix == ".html":
        parser = _SafetyHTMLParser(rel, problems)
        parser.feed(source)
        parser.close()
    return problems


def test_frontend_static_rules() -> None:
    root = Path(settings.frontend_dir)
    problems: list[str] = []
    scanned: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in (".js", ".html"):
            continue
        scanned.append(path)
        rel = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8")
        problems.extend(scan_frontend_source(rel, source, path.suffix))
    assert any(p.as_posix().endswith("js/api.js") for p in scanned), (
        "тест не проверил js/api.js (пустой набор файлов?)"
    )
    assert not problems, "\n".join(problems)


def test_frontend_static_scanner_fixtures() -> None:
    assert scan_frontend_source("ok.html", '<script type="module" src="/js/app.js"></script>', ".html") == []
    assert scan_frontend_source("ok.js", "el.textContent = 'x';", ".js") == []
    assert scan_frontend_source("bad1.html", '<script type="module">alert(1)</script>', ".html")
    assert scan_frontend_source("bad2.html", "<STYLE>body{}</STYLE>", ".html")
    assert scan_frontend_source("bad3.html", '<div ONCLICK="x()"></div>', ".html")
    assert scan_frontend_source("bad4.html", '<div style = "color:red"></div>', ".html")
    assert scan_frontend_source("bad5.html", '<script\n type="module"\n>alert(1)</script>', ".html")
    assert scan_frontend_source("bad6.html", '<a href = "https://evil.test">x</a>', ".html")
    assert scan_frontend_source("bad7.js", "el.innerHTML += 'x';", ".js")
    assert scan_frontend_source("bad8.js", 'el.setAttribute(\n  "style", "color:red");', ".js")
    assert scan_frontend_source("bad9.js", "el.setAttribute( 'style', 'color:red');", ".js")
