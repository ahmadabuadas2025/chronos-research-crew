"""Wikidata as a source (free). Port of Chronos Atlas agents/src/wikidata.ts plus SPARQL harvesting.

An item's statements are rendered as plain text, one statement per line ending in its references
("| refs: ..."), or "| refs: none" when it has none or only "imported from Wikimedia project".
That text is the snapshot agents quote from, so the tier rule can tell referenced statements
from bare ones. Only claims that carry references count as tier 1.
"""
from __future__ import annotations

import re
from typing import Any

from .. import fetch

API = "https://www.wikidata.org/w/api.php"
SPARQL = "https://query.wikidata.org/sparql"
PROPS: dict[str, str] = {
    "P31": "instance of", "P21": "sex or gender", "P569": "date of birth", "P570": "date of death",
    "P19": "place of birth", "P20": "place of death", "P39": "position held", "P22": "father", "P25": "mother",
    "P53": "family", "P1559": "name in native language", "P580": "start time", "P582": "end time",
    "P1365": "replaces", "P1366": "replaced by", "P585": "point in time", "P276": "location", "P17": "country",
    "P1705": "native label", "P248": "stated in", "P854": "reference URL", "P304": "page(s)", "P813": "retrieved",
    "P143": "imported from Wikimedia project", "P4656": "Wikimedia import URL", "P887": "based on heuristic",
    "P1480": "sourcing circumstances", "P1319": "earliest date", "P1326": "latest date",
    "P571": "inception", "P576": "dissolved, abolished or demolished date", "P577": "publication date",
    "P50": "author", "P710": "participant", "P1344": "participant in", "P106": "occupation",
    "P625": "coordinate location", "P131": "located in the administrative territorial entity",
    "P112": "founded by", "P1343": "described by source", "P2348": "time period", "P361": "part of",
    "P407": "language of work or name", "P495": "country of origin", "P1071": "location of creation",
    "P18": "image", "P27": "country of citizenship", "P140": "religion or worldview", "P1448": "official name", "P279": "subclass of",
}
NOT_A_REFERENCE = {"P143", "P4656", "P887", "P813"}
FIELD_PROPS = {"P569": "born", "P570": "died", "P585": "when", "P580": "start", "P582": "end",
               "P571": "founded", "P577": "when"}


def _api(params: dict, tries: int = 4) -> dict:
    import time
    for i in range(tries):
        try:
            return fetch.get_json(API, params={"format": "json", **params}, ttl_days=14)
        except fetch.FetchRefused as e:
            if i + 1 == tries or not any(k in str(e) for k in ("too-busy", "maxlag", "HTTP 5", "ratelimited")):
                raise
            time.sleep(5 * (i + 1) ** 2)  # Wikidata asks clients to back off
    raise RuntimeError("unreachable")


def entities(ids: list[str], props: str = "labels|claims|sitelinks") -> dict[str, dict]:
    out: dict[str, dict] = {}
    ids = [i for i in dict.fromkeys(ids) if re.fullmatch(r"Q\d+", i)]
    for i in range(0, len(ids), 50):
        j = _api({"action": "wbgetentities", "ids": "|".join(ids[i:i + 50]), "props": props, "languages": "en|ar"})
        out.update(j.get("entities") or {})
    return out


def wd_year(v: dict) -> tuple[str, int | None]:
    """A time value as (text, year or None). BCE negative. Precision < 9 (decade, century) gives no year."""
    m = re.match(r"^([+-])(\d+)-", v.get("time", ""))
    if not m:
        return v.get("time", "?"), None
    y = int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    p = int(v.get("precision", 9))
    if p >= 9:
        return str(y), y
    if p == 8:
        return f"{y}s (decade)", None
    if p == 7:
        c = (abs(y) + 99) // 100
        return f"century {c}{' BCE' if y < 0 else ''}", None
    return str(y), None


def snak_text(s: dict, labels: dict[str, str]) -> str:
    if s.get("snaktype") != "value" or not s.get("datavalue"):
        return "unknown value" if s.get("snaktype") == "somevalue" else "no value"
    dv = s["datavalue"]
    v = dv["value"]
    t = dv.get("type")
    if t == "wikibase-entityid":
        return f"{v['id']} ({labels.get(v['id'], '?')})"
    if t == "time":
        return wd_year(v)[0]
    if t == "monolingualtext":
        return f"{v['text']} [{v['language']}]"
    if t == "string":
        return str(v)
    if t == "quantity":
        return str(v.get("amount"))
    if t == "globecoordinate":
        return f"{v.get('latitude'):.4f}, {v.get('longitude'):.4f}"
    return str(v)


def _prop_name(p: str) -> str:
    return f"{p} {PROPS.get(p, '')}".strip()


def render_entity(e: dict, labels: dict[str, str]) -> str:
    """One line per statement: value, qualifiers, then references."""
    en = (e.get("labels") or {}).get("en", {}).get("value", "?")
    ar = (e.get("labels") or {}).get("ar", {}).get("value", "?")
    lines = [f"{e['id']} | label en = {en} | label ar = {ar}"]
    for p, claims in (e.get("claims") or {}).items():
        if p not in PROPS:
            continue
        for c in claims:
            if c.get("rank") == "deprecated":
                continue
            quals = [f"{PROPS[q]} = {', '.join(snak_text(s, labels) for s in ss)}"
                     for q, ss in (c.get("qualifiers") or {}).items() if q in PROPS]
            refs = []
            for r in c.get("references") or []:
                parts = [f"{PROPS.get(q, q)} = {', '.join(snak_text(s, labels) for s in ss)}"
                         for q, ss in (r.get("snaks") or {}).items() if q not in NOT_A_REFERENCE]
                if parts:
                    refs.append("; ".join(parts))
            lines.append(" | ".join([e["id"], f"{_prop_name(p)} = {snak_text(c['mainsnak'], labels)}", *quals,
                                     f"refs: {' || '.join(refs) if refs else 'none'}"]))
    return "\n".join(lines)


def _ids_in(e: dict) -> list[str]:
    out: set[str] = set()

    def walk(s: dict) -> None:
        dv = s.get("datavalue") or {}
        if dv.get("type") == "wikibase-entityid":
            out.add(dv["value"]["id"])

    for p, cs in (e.get("claims") or {}).items():
        if p not in PROPS:
            continue
        for c in cs:
            walk(c["mainsnak"])
            for ss in (c.get("qualifiers") or {}).values():
                for s in ss:
                    walk(s)
            for r in c.get("references") or []:
                for ss in (r.get("snaks") or {}).values():
                    for s in ss:
                        walk(s)
    return sorted(out)


def entity_url(qid: str) -> str:
    return f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json"


def item(qid: str) -> dict:
    """The item's statements as a snapshot, plus parsed facts code can use directly."""
    if not re.fullmatch(r"Q\d+", qid or ""):
        raise ValueError("not a Wikidata item id")
    e = entities([qid]).get(qid)
    if not e or "claims" not in e:
        raise ValueError(f"{qid} not found")
    others = entities(_ids_in(e), "labels")
    labels = {i: (x.get("labels") or {}).get("en", {}).get("value")
              or (x.get("labels") or {}).get("ar", {}).get("value") or "?" for i, x in others.items()}
    text = render_entity(e, labels)
    snap = fetch.save_snapshot(entity_url(qid), text)
    claims = e.get("claims") or {}

    def first_id(p: str) -> str | None:
        for c in claims.get(p, []):
            dv = c["mainsnak"].get("datavalue") or {}
            if dv.get("type") == "wikibase-entityid":
                return dv["value"]["id"]
        return None

    coords = None
    for c in claims.get("P625", []):
        dv = c["mainsnak"].get("datavalue") or {}
        if dv.get("type") == "globecoordinate":
            coords = (round(dv["value"]["longitude"], 4), round(dv["value"]["latitude"], 4))
            break
    g = first_id("P21")
    return {
        **snap, "text": text, "qid": qid,
        "label_en": (e.get("labels") or {}).get("en", {}).get("value"),
        "label_ar": (e.get("labels") or {}).get("ar", {}).get("value"),
        "sitelinks": len(e.get("sitelinks") or {}),
        "instance_of": [snak_text(c["mainsnak"], labels) for c in claims.get("P31", [])],
        "gender": "male" if g == "Q6581097" else "female" if g == "Q6581072" else None,
        "coords": coords, "labels": labels, "entity": e,
    }


def statement_lines(text: str) -> list[dict]:
    """Parse rendered lines back into {prop, value, referenced, line} (for code-built claims)."""
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split(" | ")
        if len(parts) < 3:
            continue
        m = re.match(r"^(P\d+) [^=]* = (.*)$", parts[1])
        if not m:
            continue
        out.append({"prop": m.group(1), "value": m.group(2), "line": line,
                    "referenced": parts[-1].startswith("refs: ") and parts[-1] != "refs: none"})
    return out


def search(text: str, language: str = "en", limit: int = 7) -> list[dict]:
    j = _api({"action": "wbsearchentities", "search": text, "language": language, "limit": str(limit),
              "type": "item"})
    return [{"id": s["id"], "label": s.get("label", ""), "description": s.get("description", "")}
            for s in j.get("search", [])]


def sparql(query: str) -> list[dict]:
    j = fetch.get_json(SPARQL, params={"query": query, "format": "json"}, ttl_days=7, timeout=90)
    rows = []
    for b in j.get("results", {}).get("bindings", []):
        rows.append({k: v.get("value") for k, v in b.items()})
    return rows


def qid_of(uri: str | None) -> str | None:
    if not uri:
        return None
    m = re.search(r"/(Q\d+)$", uri)
    return m.group(1) if m else None


# ---------------------------------------------------------------- harvest queries per cell

EVENT_CLASSES = {
    "Q178561": "battle", "Q188055": "siege", "Q131569": "treaty", "Q124734": "rebellion",
    "Q3199915": "massacre", "Q831663": "military campaign", "Q198": "war", "Q1261499": "naval battle",
    "Q2223653": "conquest", "Q1006311": "war of succession", "Q625298": "peace treaty",
    "Q10931": "revolution", "Q2001676": "invasion", "Q1371150": "sack", "Q3839081": "disaster",
    "Q7944": "earthquake", "Q12184": "pandemic", "Q3241045": "epidemic",
}
CITY_CLASSES = {"Q515": "city", "Q486972": "human settlement", "Q15661340": "ancient city",
                "Q1549591": "big city", "Q839954": "archaeological site", "Q133442": "fortified town",
                "Q2264924": "port settlement"}
DOC_CLASSES = {"Q7725634": "literary work", "Q47461344": "written work", "Q571": "book", "Q131569": "treaty",
               "Q1640824": "inscription", "Q87167": "manuscript", "Q17518461": "chronicle",
               "Q1371849": "letter"}


def _values(d: dict[str, str]) -> str:
    return " ".join(f"wd:{q}" for q in d)


def _box(bbox: list[float]) -> str:
    w, s, e, n = bbox
    return (f"FILTER(?lon >= {w} && ?lon <= {e} && ?lat >= {s} && ?lat <= {n})")


def harvest_events(bbox: list[float], start: int, end: int, limit: int = 60) -> list[dict]:
    q = f"""
SELECT ?item ?cls ?date ?lat ?lon ?sl WHERE {{
  VALUES ?cls {{ {_values(EVENT_CLASSES)} }}
  ?item wdt:P31 ?cls .
  {{ ?item wdt:P585 ?date }} UNION {{ ?item wdt:P580 ?date }}
  FILTER(YEAR(?date) >= {start} && YEAR(?date) <= {end})
  {{ ?item p:P625/psv:P625 ?c }} UNION {{ ?item wdt:P276 ?loc . ?loc p:P625/psv:P625 ?c }}
  ?c wikibase:geoLatitude ?lat ; wikibase:geoLongitude ?lon .
  {_box(bbox)}
  ?item wikibase:sitelinks ?sl .
}} ORDER BY DESC(?sl) LIMIT {limit * 3}"""
    return _dedupe(sparql(q), "event", limit)


def harvest_figures(bbox: list[float], start: int, end: int, limit: int = 60, focus: str = "all") -> list[dict]:
    # People who died in the cell's region and period (place of death, else place of birth).
    focus_filter = ""
    if focus == "islamic":
        # Muslim religion (P140 Islam or a subclass branch) OR an occupation typical of the sources
        focus_filter = "OPTIONAL { ?item wdt:P140 ?rel }"
    q = f"""
SELECT ?item ?date ?lat ?lon ?sl ?rel WHERE {{
  ?item wdt:P31 wd:Q5 ; wdt:P570 ?date .
  FILTER(YEAR(?date) >= {start} && YEAR(?date) <= {end})
  {{ ?item wdt:P20 ?pl }} UNION {{ ?item wdt:P19 ?pl }}
  ?pl p:P625/psv:P625 ?c .
  ?c wikibase:geoLatitude ?lat ; wikibase:geoLongitude ?lon .
  {_box(bbox)}
  ?item wikibase:sitelinks ?sl .
  {focus_filter}
}} ORDER BY DESC(?sl) LIMIT {limit * 3}"""
    return _dedupe(sparql(q), "figure", limit)


def harvest_cities(bbox: list[float], start: int, end: int, limit: int = 30) -> list[dict]:
    q = f"""
SELECT ?item ?cls ?date ?lat ?lon ?sl WHERE {{
  VALUES ?cls {{ {_values(CITY_CLASSES)} }}
  ?item wdt:P31 ?cls ; wdt:P571 ?date .
  FILTER(YEAR(?date) >= {start} && YEAR(?date) <= {end})
  ?item p:P625/psv:P625 ?c .
  ?c wikibase:geoLatitude ?lat ; wikibase:geoLongitude ?lon .
  {_box(bbox)}
  ?item wikibase:sitelinks ?sl .
}} ORDER BY DESC(?sl) LIMIT {limit * 3}"""
    return _dedupe(sparql(q), "city", limit)


def harvest_documents(bbox: list[float], start: int, end: int, limit: int = 20) -> list[dict]:
    # Written works whose author died in the region during the period (author first: far cheaper).
    q = f"""
SELECT ?item ?date ?lat ?lon ?sl WHERE {{
  ?a wdt:P31 wd:Q5 ; wdt:P570 ?ad ; wdt:P20 ?pl .
  FILTER(YEAR(?ad) >= {start} && YEAR(?ad) <= {end + 30})
  ?pl p:P625/psv:P625 ?c .
  ?c wikibase:geoLatitude ?lat ; wikibase:geoLongitude ?lon .
  {_box(bbox)}
  ?item wdt:P50 ?a .
  OPTIONAL {{ ?item wdt:P577|wdt:P571 ?date }}
  ?item wikibase:sitelinks ?sl .
}} ORDER BY DESC(?sl) LIMIT {limit * 3}"""
    def yr(d: str) -> int | None:
        m = re.match(r"^\+?(-?\d+)-", d or "")
        return int(m.group(1)) if m else None
    rows = [r for r in sparql(q) if yr(r.get("date", "")) is None or start <= yr(r["date"]) <= end]
    return _dedupe(rows, "document", limit)


def _dedupe(rows: list[dict], kind: str, limit: int) -> list[dict]:
    seen: dict[str, dict] = {}
    for r in rows:
        qid = qid_of(r.get("item"))
        if not qid or qid in seen:
            continue
        seen[qid] = {"qid": qid, "kind": kind, "date": (r.get("date") or "")[:12],
                     "lat": float(r["lat"]) if r.get("lat") else None,
                     "lon": float(r["lon"]) if r.get("lon") else None,
                     "sitelinks": int(float(r.get("sl") or 0)),
                     "class": EVENT_CLASSES.get(qid_of(r.get("cls")) or "", None)
                     or CITY_CLASSES.get(qid_of(r.get("cls")) or "", None)
                     or DOC_CLASSES.get(qid_of(r.get("cls")) or "", None),
                     "religion": qid_of(r.get("rel"))}
    return sorted(seen.values(), key=lambda x: -x["sitelinks"])[:limit]


def labels_for(qids: list[str]) -> dict[str, dict[str, Any]]:
    ents = entities(qids, "labels|descriptions")
    return {q: {"en": (e.get("labels") or {}).get("en", {}).get("value"),
                "ar": (e.get("labels") or {}).get("ar", {}).get("value"),
                "description": (e.get("descriptions") or {}).get("en", {}).get("value")}
            for q, e in ents.items()}
