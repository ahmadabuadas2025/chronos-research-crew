"""Other read-only sources: web search (Serper), Wikipedia (to find sources only), Pleiades,
OpenITI, Wikimedia Commons, and reading any allowed page as a snapshot."""
from __future__ import annotations

import os
import re
import urllib.parse

from .. import fetch, tiers


def web_search(query: str, num: int = 8) -> list[dict]:
    """Google results through Serper (free tier). Empty list when no SERPER_API_KEY is set."""
    key = (os.getenv("SERPER_API_KEY") or "").strip()
    if not key:
        return []
    r = fetch.request("https://google.serper.dev/search", "POST", json_body={"q": query, "num": num},
                      headers={"X-API-KEY": key, "Content-Type": "application/json"}, ttl_days=7)
    if r["status"] != 200:
        return []
    import json
    j = json.loads(r["text"])
    out = []
    for it in j.get("organic", [])[:num]:
        url = it.get("link", "")
        out.append({"title": it.get("title", ""), "url": url, "snippet": it.get("snippet", ""),
                    "tier": tiers.tier_of(url), "readable": _readable(url)})
    return out


def _readable(url: str) -> bool:
    try:
        fetch.check_url(url)
        return True
    except fetch.FetchRefused:
        return False


def wikipedia_sources(title: str, lang: str = "en") -> list[dict]:
    """External links cited by a Wikipedia article: leads to sources. Wikipedia itself never counts."""
    host = f"{lang}.wikipedia.org"
    j = fetch.get_json(f"https://{host}/w/api.php", params={
        "action": "query", "prop": "extlinks", "titles": title, "ellimit": "200", "format": "json"}, ttl_days=14)
    links = []
    for page in (j.get("query", {}).get("pages") or {}).values():
        for el in page.get("extlinks", []):
            u = el.get("*") or el.get("url") or ""
            if u.startswith("https://"):
                links.append(u)
    out = [{"url": u, "tier": tiers.tier_of(u), "readable": _readable(u)} for u in dict.fromkeys(links)]
    return sorted(out, key=lambda x: (x["tier"], not x["readable"]))[:40]


def pleiades_place(pid: str) -> dict:
    """A Pleiades place (ancient places gazetteer, tier 1) as a text snapshot."""
    if not re.fullmatch(r"\d{3,9}", pid):
        raise ValueError("Pleiades ids are numbers")
    url = f"https://pleiades.stoa.org/places/{pid}/json"
    j = fetch.get_json(url, ttl_days=30)
    lines = [f"Pleiades {pid} | title = {j.get('title')}",
             f"Pleiades {pid} | description = {j.get('description')}",
             f"Pleiades {pid} | representative point (lon, lat) = {j.get('reprPoint')}"]
    for n in j.get("names", [])[:12]:
        lines.append(f"Pleiades {pid} | name = {n.get('romanized') or n.get('attested')} | "
                     f"attested = {n.get('attested')} | periods = {', '.join(a.get('timePeriod', '') for a in n.get('attestations', []))}")
    for c in j.get("connectsWith", [])[:5]:
        lines.append(f"Pleiades {pid} | connects with = {c}")
    text = "\n".join(lines)
    snap = fetch.save_snapshot(url, text)
    return {**snap, "text": text, "coords": j.get("reprPoint")}


def pleiades_search(name: str) -> list[dict]:
    """Find Pleiades places by name, through Wikidata's Pleiades ID property (P1584)."""
    from . import wikidata
    q = f"""SELECT ?item ?pid ?label WHERE {{
  ?item wdt:P1584 ?pid ; rdfs:label ?label .
  FILTER(LANG(?label) = "en" && CONTAINS(LCASE(?label), "{name.lower().replace('"', '')}"))
}} LIMIT 10"""
    return [{"qid": wikidata.qid_of(r.get("item")), "pleiades_id": r.get("pid"), "label": r.get("label")}
            for r in wikidata.sparql(q)]


def openiti_author_search(name: str) -> list[dict]:
    """OpenITI authors via Wikidata (P10380? not stable) — falls back to the GitHub metadata file."""
    url = "https://raw.githubusercontent.com/OpenITI/kitab-metadata-automation/master/output/OpenITI_Github_clone_metadata_light.csv"
    try:
        r = fetch.request(url, ttl_days=30)
    except fetch.FetchRefused:
        return []
    out = []
    needle = name.lower()
    for line in r["text"].splitlines()[1:]:
        if needle in line.lower():
            out.append(line[:300])
        if len(out) >= 10:
            break
    return [{"row": x} for x in out]


def read_source(url: str) -> dict:
    """Fetch an allowed page as text (snapshot kept). Returns url, sha256, tier and the text."""
    if "wikidata.org" in url:
        m = re.search(r"(Q\d+)", url)
        if m:
            from . import wikidata
            it = wikidata.item(m.group(1))
            return {"url": it["url"], "sha256": it["sha256"], "path": it["path"], "tier": 1, "text": it["text"],
                    "retrieved_at": it["retrieved_at"]}
    if re.search(r"\.wikipedia\.org/", url):
        raise fetch.FetchRefused("Wikipedia is used to find sources, never as a source: use wikipedia_sources")
    page = fetch.read_page(url)
    page["tier"] = tiers.tier_of(url)
    return page


# ---------------------------------------------------------------- Wikimedia Commons

COMMONS = "https://commons.wikimedia.org/w/api.php"


def commons_search(query: str, limit: int = 10) -> list[dict]:
    j = fetch.get_json(COMMONS, params={
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"filetype:bitmap {query}",
        "gsrnamespace": "6", "gsrlimit": str(limit), "prop": "imageinfo|categories",
        "iiprop": "url|extmetadata", "iiurlwidth": "640", "cllimit": "20"}, ttl_days=14)
    out = []
    for p in (j.get("query", {}).get("pages") or {}).values():
        info = (p.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}

        def m(k: str) -> str:
            return re.sub(r"<[^>]+>", "", str((meta.get(k) or {}).get("value", ""))).strip()

        out.append({
            "file": p.get("title", "").removeprefix("File:"),
            "page_url": info.get("descriptionurl", ""),
            "thumb_url": info.get("thumburl") or info.get("url", ""),
            "license_name": m("LicenseShortName"),
            "license_url": m("LicenseUrl") or None,
            "credit": (m("Artist") or m("Credit") or "Unknown author")[:200],
            "description": m("ImageDescription")[:400],
            "categories": [c.get("title", "").removeprefix("Category:") for c in p.get("categories", [])],
        })
    return out


def is_commons_url(url: str) -> bool:
    h = urllib.parse.urlsplit(url).hostname or ""
    return h in ("commons.wikimedia.org", "upload.wikimedia.org")
