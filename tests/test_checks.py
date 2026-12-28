"""Unit tests for every deterministic check."""
from chronos_research import checks, fetch, tiers
from chronos_research.quote import excerpt_around, find_quote, quote_in

WD = "https://www.wikidata.org/wiki/Special:EntityData/Q1530.json"
WD_TEXT = ("Q1530 | label en = Baghdad | label ar = بغداد\n"
           "Q1530 | P571 inception = 762 | refs: stated in = Q1 (Encyclopaedia Iranica)\n"
           "Q1530 | P571 inception = 763 | refs: none")


def _ev(url, text, quote):
    snap = fetch.save_snapshot(url, text)
    m = find_quote(text, quote)
    return {"url": url, "quote": quote, "snapshot_sha256": snap["sha256"],
            "excerpt": excerpt_around(text, m) if m else None}


# ---- quote_check


def test_quote_normalizes_whitespace_diacritics_and_quotes():
    text = "Hārūn al-Rashīd   died at Ṭūs in 809, “the caliph” wrote…"
    assert quote_in(text, "Harun al-Rashid died at Tus in 809")
    assert quote_in(text, '"the caliph" wrote')
    assert not quote_in(text, "Harun al-Rashid died at Tus in 810")


def test_quote_arabic_marks_and_tatweel():
    assert quote_in("تُوُفِّيَ هارون الرشيد سنة ١٩٣ هـ", "توفي هارون الرشيد سنة")
    assert quote_in("هـــارون الرشيد خليفة عباسي", "هارون الرشيد خليفة")


def test_quote_check_needs_a_stored_snapshot():
    assert "no stored snapshot" in checks.quote_check({"url": "https://x.edu/a", "quote": "something long enough"})
    ev = _ev(WD, WD_TEXT, "Q1530 | P571 inception = 762 | refs: stated in = Q1 (Encyclopaedia Iranica)")
    assert checks.quote_check(ev) is None
    bad = dict(ev, quote="Q1530 | P571 inception = 726 | refs: stated in")
    assert "not found" in checks.quote_check(bad)
    assert "shorter" in checks.quote_check(dict(ev, quote="762"))


# ---- source_rule


def test_wikidata_tier_depends_on_references():
    ref = _ev(WD, WD_TEXT, "Q1530 | P571 inception = 762 | refs: stated in = Q1 (Encyclopaedia Iranica)")
    bare = _ev(WD, WD_TEXT, "Q1530 | P571 inception = 763 | refs: none")
    assert tiers.tier_of(ref["url"], ref["quote"], ref["excerpt"]) == 1
    assert tiers.tier_of(bare["url"], bare["quote"], bare["excerpt"]) == 3
    assert checks.source_rule([ref]) is None
    assert "needs one tier-1" in checks.source_rule([bare])


def test_source_rule_two_independent_tier2():
    a = _ev("https://www.britannica.com/x", "The city was founded in 762 by al-Mansur.", "founded in 762 by al-Mansur")
    b = _ev("https://www.metmuseum.org/y", "Baghdad, founded in 762 by al-Mansur, grew fast.", "founded in 762 by al-Mansur")
    c = _ev("https://www.britannica.com/z", "Founded in 762 by al-Mansur as the Round City.", "Founded in 762 by al-Mansur")
    assert checks.source_rule([a, b]) is None
    assert checks.source_rule([a, c]) is not None  # same site twice is not independent
    blog = _ev("https://someblog.example.com/p", "Baghdad was founded in 762 by al-Mansur.", "founded in 762 by al-Mansur")
    assert checks.source_rule([blog]) is not None


def test_university_and_scholarly_hosts_are_tier1():
    assert tiers.tier_of("https://history.stanford.edu/page") == 1
    assert tiers.tier_of("https://iranicaonline.org/articles/baghdad") == 1
    assert tiers.tier_of("https://en.wikipedia.org/wiki/Baghdad") == 3


# ---- schema


def _figure(**kw):
    r = {"id": "harun-al-rashid", "name": {"en": "Harun al-Rashid", "ar": "هارون الرشيد", "ar_reviewed": False},
         "kind": "ruler", "is_companion": False, "roles": ["caliph"], "gender": "male", "born": {"year": 763},
         "died": {"year": 809}, "dating": "historical", "polity_ids": [], "reigns": [], "tags": [], "image_id": None,
         "religious": False, "wikidata_qid": "Q131711", "openiti_id": None, "sitelinks": None,
         "summary": {"en": "Harun al-Rashid (763–809).", "ar": "هارون الرشيد (٧٦٣–٨٠٩).", "ar_reviewed": False},
         "body": None, "created_by": "agent", "agent_model": "groq/openai/gpt-oss-120b", "verified_by": None,
         "review_status": "agent_verified", "updated_at": "2026-12-28", "certainty": "high", "source_ids": ["wikidata"]}
    r.update(kw)
    return r


def test_schema_accepts_a_valid_figure():
    assert checks.schema_check("figures", _figure()) == []


def test_schema_rejects_year_zero_bad_slug_and_missing_model():
    errs = checks.schema_check("figures", _figure(born={"year": 0}, id="Harun Al Rashid", agent_model=None))
    joined = " ".join(errs)
    assert "no year 0" in joined
    assert "id" in joined
    assert "agent_model" in joined


def test_schema_rejects_unknown_fields():
    assert checks.schema_check("figures", _figure(disputed=[]))


# ---- religious


def test_religious_records_are_forced_to_draft():
    rec, forced = checks.force_religious_draft("figures", _figure(kind="prophet", religious=True))
    assert forced and rec["review_status"] == "draft"
    rec, forced = checks.force_religious_draft("figures", _figure(is_companion=True))
    assert forced and rec["review_status"] == "draft"
    ev = {"category": "religious", "review_status": "agent_verified"}
    assert checks.force_religious_draft("events", ev)[0]["review_status"] == "draft"
    rec, forced = checks.force_religious_draft("figures", _figure())
    assert not forced and rec["review_status"] == "agent_verified"


# ---- images


def test_licence_allowlist():
    for ok in ("Public domain", "PD-old-100", "CC0", "CC BY 4.0", "CC BY-SA 3.0", "cc-by-sa-4.0"):
        assert checks.licence_ok(ok), ok
    for bad in ("CC BY-NC 2.0", "CC BY-ND 4.0", "CC BY-NC-SA 3.0", "Fair use", "All rights reserved", ""):
        assert not checks.licence_ok(bad), bad


def test_no_images_of_prophets_or_companions():
    img = {"file": "Coin of Harun.jpg", "license_name": "CC0", "page_url": "https://commons.wikimedia.org/wiki/File:x.jpg",
           "description": "", "categories": []}
    assert checks.image_check(img, _figure(), "figures") is None
    assert "prophets or companions" in checks.image_check(img, _figure(kind="prophet"), "figures")
    assert "prophets or companions" in checks.image_check(img, _figure(is_companion=True), "figures")
    named = dict(img, file="Miniature of the Prophet Muhammad.jpg")
    assert checks.image_check(named, None, "events") is not None
    cat = dict(img, categories=["Abu Bakr"])
    assert checks.image_check(cat, None, "events") is not None
    nc = dict(img, license_name="CC BY-NC 2.0")
    assert "licence" in checks.image_check(nc, None, "events")
    assert checks.image_check(dict(img, page_url="https://flickr.com/x"), None, "events")


# ---- placeholders, Arabic, numbers


def test_placeholders_block():
    rec = _figure(summary={"en": "x", "ar": "[PLACEHOLDER: Arabic summary]", "ar_reviewed": False})
    assert checks.placeholders_in(rec) == ["[PLACEHOLDER: Arabic summary]"]


def test_arabic_logical_order():
    assert checks.arabic_check("هارون الرشيد") == []
    assert checks.arabic_check("ﻫﺎﺭﻭﻥ")  # presentation forms = visual order
    assert checks.arabic_check("\u200fهارون")  # RLM
    assert checks.arabic_check("محمد ﷺ") == []  # the honorific ligature is allowed


def test_summary_numbers_must_be_verified():
    assert checks.summary_numbers_ok("Battle of Talas, 751.", ["751"]) == []
    assert checks.summary_numbers_ok("Battle of Talas, 751, with 30000 men.", ["751"]) == ["30000"]
