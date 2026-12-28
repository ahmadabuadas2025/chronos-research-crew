"""Source tiers (port of Chronos Atlas lib/agents/evidence.ts tierOf / registrableDomain).

Tier 1: scholarly sources (and Wikidata statements that carry their own reference).
Tier 2: museums, national libraries, Britannica. Tier 3: everything else (never counts).
Domains you demoted after a low approval rate (data/demoted_domains.yaml, confirmed on Settings) move down
one tier here, in this crew only: the atlas CI keeps its own list.
"""
from __future__ import annotations

import urllib.parse

from . import settings
from .quote import line_with_quote

WIKIDATA_NO_REFS = "| refs: none"


def cfg() -> dict:
    return settings.load_yaml("source_tiers.yaml")


def host_of(url: str) -> str:
    h = (urllib.parse.urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def registrable_domain(url: str) -> str:
    labels = host_of(url).split(".")
    two = ".".join(labels[-2:])
    return ".".join(labels[-3:]) if two in cfg().get("public_suffixes_2", []) else two


def _in(url: str, t: dict) -> bool:
    host = host_of(url)
    return (any(host == d or host.endswith("." + d) for d in t.get("domains", []))
            or any(url.startswith(p) for p in t.get("url_prefixes", []))
            or any(host.endswith(s) for s in t.get("host_suffixes", [])))


def tier_of(url: str, quote: str = "", excerpt: str = "") -> int:
    c = cfg()
    if registrable_domain(url) == "wikidata.org":
        line = line_with_quote(excerpt, quote) if excerpt and quote else None
        base = 1 if (line and "| refs: " in line and WIKIDATA_NO_REFS not in line) else 3
    elif _in(url, c.get("tier1", {})):
        base = 1
    elif _in(url, c.get("tier2", {})):
        base = 2
    else:
        base = 3
    if registrable_domain(url) in settings.demoted_domains():
        base = min(3, base + 1)
    return base


def atlas_tier_of(url: str, quote: str = "", excerpt: str = "") -> int:
    """The tier the atlas CI will compute (no local demotions)."""
    c = cfg()
    if registrable_domain(url) == "wikidata.org":
        line = line_with_quote(excerpt, quote) if excerpt and quote else None
        return 1 if (line and "| refs: " in line and WIKIDATA_NO_REFS not in line) else 3
    if _in(url, c.get("tier1", {})):
        return 1
    if _in(url, c.get("tier2", {})):
        return 2
    return 3
