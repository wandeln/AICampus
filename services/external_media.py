"""
External media in Markdown/HTML: images, videos, websites that the browser loads
from other servers on display. People may embed them; the AI chat may not add new
ones — a URL could carry personal data out without a click. Normal links are fine.

Deliberately coarse: a URL counts if its block contains anything that could embed
it. False positives only cost the AI an error message.
"""

import html
import re

from config import PUBLIC_DOMAIN

# browsers also accept /\\host (dot required: LaTeX like /\\sqrt)
_URL = re.compile(r"""(?:https?:|//(?=[\[\w])|[/\\]{2}(?=[\w-]+\.\w))[^\s)>"'\]]*""", re.I)
_OWN = re.compile(r"(?:https?:)?//" + re.escape(PUBLIC_DOMAIN or "-") + r"(?=[/?#:]|$)", re.I)
_LOCAL_IMAGE = re.compile(r"!\[[^\[\]]*\]\(/(?![/\\])[^()\s]*\)")
_LINK = re.compile(r"(?<!!)\[[^\[\]]*\]\([^()\s]*\)")
# image, tag (except links, line breaks, autolinks), CSS, mermaid image, link definition
_EMBED = re.compile(r"!\[|<(?!https?:|a\b|br\b)[a-z!]|url\s*\(|@import|\bimg\b|^[ >]*\[[^\]]+\]:", re.I | re.M)
_WHOLE = re.compile(r"<(?:style|pre|script|textarea|!--)", re.I)  # may contain blank lines
_MERMAID = re.compile(r"^[ >]*(`{3,}|~{3,})\s*mermaid.*?(?:^[ >]*\1|\Z)", re.I | re.M | re.S)


def external_media(text: str) -> set[str]:
    """URLs on other servers that the text might embed."""
    text = html.unescape(text or "").replace("\r\n", "\n")
    text = re.sub(r"\\(?=[\[\]()!])", "", text)
    text = _LINK.sub("", _LOCAL_IMAGE.sub("", text))
    blocks = [m[0] for m in _MERMAID.finditer(text)]
    blocks += [text] if _WHOLE.search(text) else [b for b in re.split(r"\n[ \t]*\n", text) if _EMBED.search(b)]
    return {u for b in blocks for u in _URL.findall(b) if not _OWN.match(u)}
