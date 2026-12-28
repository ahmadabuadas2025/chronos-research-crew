"""Read Chronos Atlas data (read-only): from a local clone (CHRONOS_ATLAS_DIR) or from GitHub.

Places each record on the work grid (region × period), counts coverage, and finds existing
records for duplicate removal (by wikidata_qid, then by name + date + place).
"""
from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import fetch, settings

TABLES = ["events", "figures", "documents", "images", "border_snapshots", "polities", "sources", "evidence",
          "muslim_rule"]


def _source() -> str:
    pref = (os.getenv("ATLAS_SOURCE") or "auto").lower()
    if pref == "local" or (pref == "auto" and settings.atlas_dir()):
        return "local"
    return "github"


@lru_cache(maxsize=None)
def load(table: str) -> list[dict]:
    """A data table as a list of records. Local clone first (fast), else raw.githubusercontent.com."""
    if table not in TABLES:
        raise ValueError(table)
    if _source() == "local" and settings.atlas_dir():
        p = settings.atlas_dir() / "data" / f"{table}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    url = f"https://raw.githubusercontent.com/{settings.atlas_repo()}/main/data/{table}.json"
    try:
        return fetch.get_json(url, ttl_days=0.04)
    except fetch.FetchRefused:
        return []


def clear_cache() -> None:
    load.cache_clear()
    _polity_index.cache_clear()


def contract() -> dict:
    """The atlas's exported data contract: schema/data-contract.json in the atlas when it exists,
    else the copy in knowledge/data-contract.json (generated from lib/data/schema.ts)."""
    if settings.atlas_dir():
        p = settings.atlas_dir() / "schema" / "data-contract.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    else:
        try:
            return fetch.get_json(f"https://raw.githubusercontent.com/{settings.atlas_repo()}/main/schema/data-contract.json",
                                  ttl_days=1)
        except (fetch.FetchRefused, json.JSONDecodeError):
            pass
    return json.loads((settings.KNOWLEDGE / "data-contract.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- grid


def regions() -> list[dict]:
    return settings.load_yaml("regions.yaml")["regions"]


def periods() -> list[dict]:
    return settings.load_yaml("periods.yaml")["periods"]


def region(name: str) -> dict:
    for r in regions():
        if r["name"].lower() == name.strip().lower():
            return r
    raise KeyError(f"unknown region {name!r}; see knowledge/regions.yaml")


def _area(b: list[float]) -> float:
    return (b[2] - b[0]) * (b[3] - b[1])


def in_bbox(lon: float, lat: float, b: list[float]) -> bool:
    return b[0] <= lon <= b[2] and b[1] <= lat <= b[3]


def region_of(lon: float | None, lat: float | None) -> str | None:
    """The smallest region whose box contains the point."""
    if lon is None or lat is None:
        return None
    hits = [r for r in regions() if in_bbox(lon, lat, r["bbox"])]
    return min(hits, key=lambda r: _area(r["bbox"]))["name"] if hits else None


def period_of(year: int | None) -> str | None:
    if year is None:
        return None
    for p in periods():
        if p["start"] <= year < p["end"] or (year == p["end"] == periods()[-1]["end"]):
            return f"{p['start']}–{p['end']}"
    return None


def period_labels() -> list[str]:
    return [f"{p['start']}–{p['end']}" for p in periods()]


# ---------------------------------------------------------------- record placement


def _year(tv: Any) -> int | None:
    if isinstance(tv, dict) and isinstance(tv.get("year"), int):
        return tv["year"]
    return None


def when_year(when: dict | None) -> int | None:
    if not when:
        return None
    if when.get("kind") == "point":
        return _year(when.get("at"))
    return _year(when.get("start"))


@lru_cache(maxsize=None)
def _polity_index() -> dict[str, dict]:
    return {p["id"]: p for p in load("polities")}


def polity_point(polity_id: str, year: int | None) -> tuple[float, float] | None:
    p = _polity_index().get(polity_id)
    if not p or not p.get("capitals"):
        return None
    caps = p["capitals"]
    if year is not None:
        for c in caps:
            if c["valid"]["start"] <= year <= c["valid"]["end"]:
                return c["lon"], c["lat"]
    return caps[0]["lon"], caps[0]["lat"]


def figure_point(f: dict) -> tuple[tuple[float, float] | None, int | None]:
    year = _year(f.get("died")) or _year(f.get("born"))
    for r in f.get("reigns") or []:
        year = year or r["valid"]["start"]
        pt = polity_point(r["polity_id"], r["valid"]["start"])
        if pt:
            return pt, year
    for pid in f.get("polity_ids") or []:
        pt = polity_point(pid, year)
        if pt:
            return pt, year
    return None, year


def place_record(table: str, r: dict) -> tuple[str | None, str | None]:
    """(region, period label) for a record, or None where it cannot be placed."""
    if table == "events":
        pl = r.get("place") or {}
        return region_of(pl.get("lon"), pl.get("lat")), period_of(when_year(r.get("when")))
    if table == "figures":
        pt, year = figure_point(r)
        return (region_of(*pt) if pt else None), period_of(year)
    if table == "documents":
        year = when_year(r.get("when"))
        fig = next((f for f in load("figures") if f["id"] == r.get("author_figure_id")), None)
        pt = figure_point(fig)[0] if fig else None
        return (region_of(*pt) if pt else None), period_of(year)
    if table == "border_snapshots":
        y = (r.get("valid") or {}).get("start")
        pt = polity_point(r["polity_id"], y)
        return (region_of(*pt) if pt else None), period_of(y)
    if table == "images":
        subj = r.get("subject") or {}
        t = {"figure": "figures", "event": "events", "document": "documents"}.get(subj.get("kind"))
        if not t:
            return None, None
        rec = next((x for x in load(t) if x["id"] == subj.get("id")), None)
        return place_record(t, rec) if rec else (None, None)
    return None, None


# ---------------------------------------------------------------- coverage

WEIGHTS = {"events": 1.0, "figures": 1.0, "documents": 1.0, "images": 0.5, "border_snapshots": 0.02}


def coverage() -> dict:
    """Counts per cell and the gap ranking (fewest weighted records × importance first)."""
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for r in regions():
        for p in period_labels():
            counts[(r["name"], p)] = {t: 0 for t in WEIGHTS}
    for table in WEIGHTS:
        for rec in load(table):
            reg, per = place_record(table, rec)
            if reg and per and (reg, per) in counts:
                counts[(reg, per)][table] += 1
    imp_r = {r["name"]: r.get("importance", 1.0) for r in regions()}
    imp_p = {f"{p['start']}–{p['end']}": p.get("importance", 1.0) for p in periods()}
    cells = []
    for (reg, per), c in counts.items():
        weighted = sum(min(c[t], 200) * w for t, w in WEIGHTS.items())
        importance = round(imp_r[reg] * imp_p[per], 3)
        gap = round(importance / (1 + weighted), 4)
        cells.append({"region": reg, "period": per, "counts": c, "weighted": round(weighted, 1),
                      "importance": importance, "gap": gap})
    ranked = sorted(cells, key=lambda x: (-x["gap"], -x["importance"]))
    for i, c in enumerate(ranked, 1):
        c["rank"] = i
    return {"regions": [r["name"] for r in regions()], "periods": period_labels(), "cells": ranked,
            "source": _source()}


def top_gap_cell(exclude: set[tuple[str, str]] | None = None) -> dict:
    for c in coverage()["cells"]:
        if not exclude or (c["region"], c["period"]) not in exclude:
            return c
    raise RuntimeError("no cell")


# ---------------------------------------------------------------- duplicates


def fold_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.category(c).startswith("M"))
    s = re.sub(r"^(the|al|el|an|ar|as|ad|at|az)[- ]", "", s)
    s = re.sub(r"\b(al|el)-", "", s)
    s = re.sub(r"\b(battle|siege|treaty) of\b", r"\1", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def name_of(table: str, r: dict) -> str:
    v = r.get("name") or r.get("title") or {}
    return v.get("en", "") if isinstance(v, dict) else str(v)


def year_of(table: str, r: dict) -> int | None:
    if table == "figures":
        return _year(r.get("died")) or _year(r.get("born"))
    return when_year(r.get("when"))


def find_existing(table: str, qid: str | None, name: str, year: int | None,
                  lonlat: tuple[float, float] | None = None) -> dict | None:
    """An existing atlas record for the same thing: same wikidata_qid, else same folded name and a
    year within 2 (and, for events with a place, within ~50 km)."""
    rows = load(table)
    if qid:
        for r in rows:
            if r.get("wikidata_qid") == qid:
                return r
    fn = fold_name(name)
    if not fn:
        return None
    for r in rows:
        if fold_name(name_of(table, r)) != fn:
            continue
        y = year_of(table, r)
        if year is not None and y is not None and abs(y - year) > 2:
            continue
        pl = r.get("place") if table == "events" else None
        if lonlat and pl and pl.get("lon") is not None:
            if _km(lonlat, (pl["lon"], pl["lat"])) > 50:
                continue
        return r
    return None


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def existing_in_cell(region_name: str, start: int, end: int) -> dict[str, list[str]]:
    """Names of records already in the atlas for a cell (planner context)."""
    b = region(region_name)["bbox"]
    out: dict[str, list[str]] = {"events": [], "figures": [], "documents": []}
    for table in out:
        for r in load(table):
            y = year_of(table, r)
            if y is None or not (start <= y <= end):
                continue
            if table == "events":
                pl = r.get("place") or {}
                if pl.get("lon") is None or not in_bbox(pl["lon"], pl["lat"], b):
                    continue
            else:
                pt = figure_point(r)[0] if table == "figures" else None
                if pt is None or not in_bbox(pt[0], pt[1], b):
                    continue
            out[table].append(name_of(table, r))
    return out


def muslim_ruled(lon: float, lat: float, year: int) -> bool:
    """True when a polity in the atlas's muslim_rule table had a capital within ~600 km at that year
    (an approximation used only for the 'islam' focus tag)."""
    ids = {m["polity_id"] for m in load("muslim_rule")}
    for pid in ids:
        pt = polity_point(pid, year)
        p = _polity_index().get(pid)
        if not pt or not p or not (p["valid"]["start"] <= year <= p["valid"]["end"]):
            continue
        if _km((lon, lat), pt) < 600:
            return True
    return False


def record_by_ref(ref: str) -> tuple[str, dict] | None:
    """'figures/al-mansur' -> (table, record)."""
    m = re.fullmatch(r"(events|figures|documents|images)/([a-z0-9-]+)", ref.strip())
    if not m:
        return None
    r = next((x for x in load(m.group(1)) if x["id"] == m.group(2)), None)
    return (m.group(1), r) if r else None


def atlas_path() -> Path | None:
    return settings.atlas_dir()
