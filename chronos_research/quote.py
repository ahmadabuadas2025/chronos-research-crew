"""Quote matching (deterministic, no model). A port of Chronos Atlas lib/agents/quote.ts, so a quote
that passes here passes the atlas's quote-check CI job too.

A quote counts as found when quote and text agree after folding case, diacritics (Latin and Arabic
marks, tatweel), typographic quotes and dashes, and runs of whitespace.
"""
from __future__ import annotations

import re
import unicodedata

SINGLE_QUOTES = re.compile("[\u2018\u2019\u201a\u201b\u2032\u02bb\u02bc\u02bd\u02be\u02bf`\u00b4]")
DOUBLE_QUOTES = re.compile("[\u201c\u201d\u201e\u201f\u2033\u00ab\u00bb]")
DASHES = re.compile("[\u2010-\u2015\u2212]")
TATWEEL = "\u0640"
MIN_QUOTE = 12
MAX_QUOTE = 600


def _fold_char(ch: str) -> str:
    if ch == TATWEEL:
        return ""
    if ch.isspace():
        return " "
    s = unicodedata.normalize("NFKD", ch.lower())
    s = "".join(c for c in s if not unicodedata.category(c).startswith("M"))
    s = SINGLE_QUOTES.sub("'", s)
    s = DOUBLE_QUOTES.sub('"', s)
    return DASHES.sub("-", s)


def fold_with_map(text: str) -> tuple[str, list[int]]:
    out: list[str] = []
    idx: list[int] = []
    last_space = True
    for i, ch in enumerate(text):
        for c in _fold_char(ch):
            if c == " ":
                if last_space:
                    continue
                last_space = True
            else:
                last_space = False
            out.append(c)
            idx.append(i)
    if out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def normalize(s: str) -> str:
    return fold_with_map(s)[0]


def find_quote(text: str, quote: str) -> tuple[int, int] | None:
    q = normalize(quote)
    if len(q) < MIN_QUOTE:
        return None
    folded, idx = fold_with_map(text)
    k = folded.find(q)
    if k < 0:
        return None
    return idx[k], idx[k + len(q) - 1] + 1


def quote_in(text: str, quote: str) -> bool:
    return find_quote(text, quote) is not None


def excerpt_around(text: str, rng: tuple[int, int], radius: int = 400) -> str:
    """A raw substring of the text around the match, widened to whole words (max ~2400 chars)."""
    a = max(0, rng[0] - radius)
    b = min(len(text), rng[1] + radius)
    while a > 0 and not text[a - 1].isspace() and rng[0] - a < radius + 60:
        a -= 1
    while b < len(text) and not text[b].isspace() and b - rng[1] < radius + 60:
        b += 1
    return text[a:b][:2400]


def line_with_quote(text: str, quote: str) -> str | None:
    m = find_quote(text, quote)
    if not m:
        return None
    a = text.rfind("\n", 0, m[0]) + 1
    e = text.find("\n", m[1])
    return text[a: len(text) if e < 0 else e]
