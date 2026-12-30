"""Convert publisher markup to plain text and optional inline title styles."""
import html
import re
from html.parser import HTMLParser


_TAGS = {"sup": "sup", "sub": "sub", "superscript": "sup", "subscript": "sub",
         "i": "i", "italic": "i", "em": "i", "b": "b", "bold": "b", "strong": "b"}
_SCRIPTS = {
    "sup": str.maketrans("0123456789+-−=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾"),
    "sub": str.maketrans("0123456789+-−=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎"),
}
_TAG = re.compile(r"</?[a-zA-Z][\w:.-]*(?:\s+[\w:.-]+\s*=[^<>]*)?\s*/?>")


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        name = tag.rsplit(":", 1)[-1]
        if name in _TAGS:
            self.styles.append(_TAGS[name])
        elif name == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag):
        style = _TAGS.get(tag.rsplit(":", 1)[-1])
        if style in self.styles:
            while self.styles.pop() != style:
                pass

    def handle_data(self, text):
        if self.cdata_elem not in ("script", "style") and text:
            self.parts.append((text, list(dict.fromkeys(self.styles))))


def title_fields(value):
    title = " ".join(str(value or "").split())
    # Some APIs escape the markup once, others twice.
    for _ in range(2):
        if "&" not in title:
            break
        title = re.sub(r"&(?:#\d+|#x[\da-f]+|[a-z][a-z\d]+);", lambda m: html.unescape(m[0]), title, flags=re.I)
    if not _TAG.search(title):
        return {"title": title}
    parser = _TitleParser()
    # Preserve less-than signs in comparisons like 0<x<1 alongside formatted text.
    parser.feed(re.sub("<", lambda m: "<" if _TAG.match(title, m.start()) else "&lt;", title))
    parser.close()
    plain = []
    for text, styles in parser.parts:
        script = next((s for s in reversed(styles) if s in _SCRIPTS), None)
        plain.append(text.translate(_SCRIPTS[script]) if script else text)
    result = {"title": "".join(plain).strip()}
    if any(styles for _, styles in parser.parts):
        result["title_parts"] = parser.parts
    return result
