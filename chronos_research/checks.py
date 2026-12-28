"""Deterministic checks (code, no AI). They run before a change set can be approved, and an agent
can never loosen them: the Research Manager may only add blockers.

- quote_check: each quote appears in its archived source text (whitespace and diacritics normalized)
- source_rule: one tier-1 source, or two independent tier-1/2 sources
- schema: validate against Chronos Atlas's exported data contract (+ the refinements JSON Schema
  cannot express: no year 0, earliest <= year <= latest, provenance rules)
- religious: anything of a religious kind is forced to review_status "draft"
- images: licence allowlist, no images of prophets or companions
- placeholders: unknown facts are [PLACEHOLDER: ...] and block approval, never guesses
- arabic: stored in logical order (no presentation forms, no bidi control characters)
"""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from typing import Any, Iterable

import jsonschema

from . import atlas, fetch, settings, tiers
from .quote import MAX_QUOTE, MIN_QUOTE, quote_in

PLACEHOLDER_RE = re.compile(r"\[PLACEHOLDER:[^\]]*\]")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def placeholder(what: str) -> str:
    return f"[PLACEHOLDER: {what}]"


# ---------------------------------------------------------------- quotes


def quote_check(ev: dict) -> str | None:
    """None when the quote is in its source's stored text; else the reason it fails."""
    q = (ev.get("quote") or "").strip()
    if len(q) < MIN_QUOTE:
        return f"quote shorter than {MIN_QUOTE} characters"
    if len(q) > MAX_QUOTE:
        return f"quote longer than {MAX_QUOTE} characters"
    sha = ev.get("snapshot_sha256")
    text = fetch.read_snapshot(sha) if sha else None
    if text is None:
        return f"no stored snapshot of {ev.get('url')} (the page was never fetched by the crew's own code)"
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != sha:
        return "snapshot file does not match its hash"
    if not quote_in(text, q):
        return f"quote not found in the stored text of {ev.get('url')}"
    exc = ev.get("excerpt")
    if exc and not quote_in(exc, q):
        return "quote not in its excerpt"
    return None


# ---------------------------------------------------------------- source rule


def source_rule(evidence: Iterable[dict]) -> str | None:
    """None when the sources pass: one tier-1, or two tier-1/2 from independent sites. Uses the
    stricter of this crew's tiers (with your demotions) and the atlas CI's tiers."""
    rows = []
    for e in evidence:
        if quote_check(e) is not None:
            continue  # a source whose quote fails never counts
        t = max(tiers.tier_of(e["url"], e.get("quote", ""), e.get("excerpt", "")),
                tiers.atlas_tier_of(e["url"], e.get("quote", ""), e.get("excerpt", "")))
        rows.append((t, tiers.registrable_domain(e["url"])))
    if any(t == 1 for t, _ in rows):
        return None
    sites = {s for t, s in rows if t == 2}
    if len(sites) >= 2:
        return None
    have = ", ".join(f"{s} (tier {t})" for t, s in rows) or "no source with a matching quote"
    return f"needs one tier-1 source or two independent tier-1/2 sources (has: {have})"


# ---------------------------------------------------------------- schema


@lru_cache(maxsize=None)
def _validator(table: str) -> jsonschema.protocols.Validator:
    c = atlas.contract()
    sch = c["tables"][table]
    item = sch.get("items", sch)
    cls = jsonschema.validators.validator_for(item)
    return cls(item, format_checker=cls.FORMAT_CHECKER)


def _years(obj: Any, path: str = "") -> Iterable[tuple[str, dict]]:
    if isinstance(obj, dict):
        if "year" in obj and isinstance(obj.get("year"), int):
            yield path, obj
        for k, v in obj.items():
            yield from _years(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _years(v, f"{path}[{i}]")


def schema_check(table: str, record: dict) -> list[str]:
    errors = []
    try:
        v = _validator(table)
        for e in sorted(v.iter_errors(record), key=lambda e: list(e.path)):
            loc = "/".join(str(p) for p in e.path) or "(record)"
            errors.append(f"{loc}: {e.message[:200]}")
    except KeyError:
        errors.append(f"no contract for table {table}")
    # Refinements JSON Schema cannot express (lib/data/schema.ts).
    for path, tv in _years(record):
        y = tv["year"]
        if y == 0:
            errors.append(f"{path}: there is no year 0")
        if not (-5000 <= y <= 2026):
            errors.append(f"{path}: year outside 5000 BCE … 2026")
        if tv.get("earliest", y) > y or y > tv.get("latest", y):
            errors.append(f"{path}: need earliest ≤ year ≤ latest")
    w = record.get("when") or {}
    if w.get("kind") == "span":
        a, b = atlas._year(w.get("start")), atlas._year(w.get("end"))
        if a is not None and b is not None and a > b:
            errors.append("when: span must start before it ends")
    for r in record.get("reigns") or []:
        if r["valid"]["start"] > r["valid"]["end"]:
            errors.append("reigns: start after end")
    if record.get("created_by") == "agent" and not record.get("agent_model"):
        errors.append("agent_model: agent-created records name their model")
    if record.get("review_status") in ("verified", "approved") and not record.get("verified_by"):
        errors.append("verified_by: verified/approved records name the verifier")
    if table == "figures" and (record.get("kind") == "prophet" or record.get("is_companion")) and record.get("image_id"):
        errors.append("image_id: always null for prophets and companions")
    return errors


# ---------------------------------------------------------------- religious


def is_religious(table: str, r: dict) -> bool:
    """Same rule as Chronos Atlas lib/agents/evidence.ts isReligiousRecord."""
    if table == "sacred_sequence" or r.get("religious") is True:
        return True
    if table == "figures":
        return r.get("kind") == "prophet" or r.get("is_companion") is True
    if table == "events":
        return r.get("category") == "religious"
    if table == "documents":
        return r.get("kind") == "scripture-reference" or bool(r.get("quran_refs"))
    return False


def force_religious_draft(table: str, r: dict) -> tuple[dict, bool]:
    if is_religious(table, r):
        if r.get("review_status") != "draft":
            r = {**r, "review_status": "draft"}
            return r, True
    return r, False


# ---------------------------------------------------------------- images


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower().replace("_", " ")).strip()


def _lic(s: str) -> str:
    return re.sub(r"[\s_\-]+", " ", (s or "").lower()).strip()


def licence_ok(name: str) -> bool:
    """Public domain, CC0, CC BY or CC BY-SA (any version). Never NC, ND, fair use or non-free."""
    rules = settings.load_yaml("image_rules.yaml")
    n = _lic(name)
    if not n:
        return False
    toks = n.split()
    for b in rules["licence_blocklist"]:
        b = _lic(b)
        if (" " in b and b in n) or b in toks:
            return False
    for a in rules["licence_allowlist"]:
        a = _lic(a)
        if n == a or n.startswith(a + " ") or (a in ("pd", "cc0", "public domain") and n.startswith(a)):
            return True
    return False


def blocked_subject_term(*texts: str) -> str | None:
    rules = settings.load_yaml("image_rules.yaml")
    blob = " ".join(_norm(t) for t in texts if t)
    for term in rules["blocked_subject_terms"]:
        if re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", blob):
            return term
    return None


def image_check(img: dict, subject: dict | None, subject_table: str) -> str | None:
    """None when the image may be used; else why not. Enforced in code, whatever a prompt says."""
    if not licence_ok(img.get("license_name") or (img.get("license") or {}).get("name", "")):
        return f"licence not allowed: {img.get('license_name') or (img.get('license') or {}).get('name')!r}"
    if subject_table == "figures" and subject and (subject.get("kind") == "prophet" or subject.get("is_companion")):
        return "no images of prophets or companions"
    if subject and is_religious(subject_table, subject) and subject_table == "figures":
        return "no images of religious figures"
    term = blocked_subject_term(img.get("file", ""), img.get("description", ""), " ".join(img.get("categories", [])),
                                img.get("caption_en", ""))
    if term:
        return f"image names a prophet or companion ({term!r})"
    if not str(img.get("page_url", "")).startswith("https://commons.wikimedia.org/"):
        return "images come from Wikimedia Commons only"
    return None


# ---------------------------------------------------------------- placeholders & arabic


def placeholders_in(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found += PLACEHOLDER_RE.findall(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            found += placeholders_in(v)
    elif isinstance(obj, list):
        for v in obj:
            found += placeholders_in(v)
    return found


BIDI_CONTROLS = set("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u061c")


def arabic_check(text: str) -> list[str]:
    """Arabic is stored in logical order: base letters (U+0600–06FF, 0750–077F), no presentation
    forms (U+FB50–FDFF, FE70–FEFF; ﷺ U+FDFA is allowed), no bidi control characters."""
    problems = []
    if not text or PLACEHOLDER_RE.search(text):
        return problems
    if not re.search(r"[\u0600-\u06ff]", text):
        problems.append("no Arabic letters")
    for ch in text:
        cp = ord(ch)
        if ch in BIDI_CONTROLS:
            problems.append(f"bidi control U+{cp:04X}")
        elif (0xFB50 <= cp <= 0xFDFF and cp != 0xFDFA) or 0xFE70 <= cp <= 0xFEFF:
            problems.append(f"presentation form U+{cp:04X} (visual order)")
    return sorted(set(problems))


NUM_RE = re.compile(r"(?<![\w.])(\d{2,})(?![\w])")


def summary_numbers_ok(summary: str, allowed: Iterable[str]) -> list[str]:
    """Every number in a summary must be one of the record's verified values (no invented dates)."""
    ok = set()
    for a in allowed:
        ok.update(NUM_RE.findall(str(a)))
    return [n for n in NUM_RE.findall(summary or "") if n not in ok]


def slug(s: str) -> str:
    s = atlas.fold_name(s).replace(" ", "-")
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:80] or "record"
