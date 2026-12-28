"""Briefs, the work grid and coverage (fixture atlas)."""
import pytest

from chronos_research import atlas, briefs
from chronos_research.pipeline import sub_cells, tier_rule
from chronos_research.schemas import Conflict, ConflictValue, ResearchBrief, parse_period


def test_parse_period():
    assert parse_period("750–950") == (750, 950)
    assert parse_period("-500–-250") == (-500, -250)
    with pytest.raises(ValueError):
        parse_period("0–100")
    with pytest.raises(ValueError):
        parse_period("950–750")


def test_brief_validation():
    with pytest.raises(ValueError):
        ResearchBrief.model_validate({"id": "x1", "mode": "verify-fix", "region": "Egypt", "period": "1250–1517"})
    with pytest.raises(ValueError):
        ResearchBrief.model_validate({"id": "x1", "region": "Egypt", "period": "1250–1517", "max_records": 51})


def test_brief_from_cell_and_question():
    b = briefs.from_cell("Mesopotamia", "750–950")
    assert b.mode == "gap-fill" and b.cell == "Mesopotamia × 750–950" and b.max_records == 50
    q, problems = briefs.from_question("Add the scholars of Baghdad 800–900", use_ai=False)
    assert q.region == "Mesopotamia" and q.period == "800–900" and "figures" in q.want and q.focus == "islamic"
    none, problems = briefs.from_question("tell me something", use_ai=False)
    assert none is None and problems


def test_verify_fix_brief_from_records():
    b = briefs.from_records(["figures/al-mansur"])
    assert b.mode == "verify-fix" and b.target_records == ["figures/al-mansur"]


def test_region_assignment_prefers_the_smallest_box():
    assert atlas.region_of(44.36, 33.31) == "Mesopotamia"   # Baghdad
    assert atlas.region_of(36.3, 33.5) == "Levant"           # Damascus
    assert atlas.region_of(31.2, 30.0) == "Egypt"            # Cairo


def test_coverage_counts_and_ranks():
    c = atlas.coverage()
    cell = next(x for x in c["cells"] if x["region"] == "Mesopotamia" and x["period"] == "750–950")
    assert cell["counts"]["figures"] == 1  # al-Mansur, placed by the Abbasid capital
    assert c["cells"][0]["gap"] >= c["cells"][-1]["gap"]


def test_duplicate_detection_by_qid_then_name():
    assert atlas.find_existing("figures", "Q31066", "", None)["id"] == "al-mansur"
    assert atlas.find_existing("figures", None, "Al-Mansur", 775)["id"] == "al-mansur"
    assert atlas.find_existing("figures", None, "al-Mansur", 900) is None


def test_sub_cells():
    assert sub_cells(750, 950) == ["750–850", "850–950"]
    assert sub_cells(1250, 1517) == ["1250–1350", "1350–1450", "1450–1517"]


def test_tier_rule_never_picks_between_equal_tiers():
    c = Conflict(id="x", subject="s", field="died", values=[
        ConflictValue(value="1441", claim_ids=["a"], urls=["u1"], best_tier=1),
        ConflictValue(value="1442", claim_ids=["b"], urls=["u2"], best_tier=1)])
    assert tier_rule(c).status == "disputed" and c.chosen is None
    c = Conflict(id="y", subject="s", field="died", values=[
        ConflictValue(value="1193", claim_ids=["a"], urls=["u1"], best_tier=1),
        ConflictValue(value="1192", claim_ids=["b"], urls=["u2"], best_tier=3)])
    assert tier_rule(c).chosen == "1193" and c.status == "resolved"


def test_all_state_lives_under_the_data_dir(workspace, monkeypatch):
    from pathlib import Path
    from chronos_research import settings
    data = settings.DATA
    for name in ("BRIEFS", "RUNS", "SNAPSHOTS", "CACHE", "CHANGESETS", "PENDING", "APPROVED", "REJECTED",
                 "APPROVALS_LOG", "LESSONS", "DEMOTED", "STATS", "EVAL_HISTORY", "EVAL_RUNS"):
        assert data in Path(getattr(settings, name)).parents, name
    assert settings.LESSONS.exists()  # seeded from knowledge/lessons.yaml
    monkeypatch.setenv("CREW_DATA_DIR", "elsewhere/state")
    assert settings.data_dir_from_env() == (settings.ROOT / "elsewhere" / "state").resolve()
    monkeypatch.setenv("CREW_DATA_DIR", "")
    assert settings.data_dir_from_env() == (settings.ROOT / "data").resolve()


def test_demotion_is_written_to_the_data_dir_only(workspace):
    from chronos_research import lessons, settings, tiers
    before = (settings.KNOWLEDGE / "source_tiers.yaml").read_text(encoding="utf-8")
    assert tiers.tier_of("https://www.britannica.com/x") == 2
    lessons.confirm_demotion("britannica.com", by="Ahmad")
    assert tiers.tier_of("https://www.britannica.com/x") == 3
    assert (settings.KNOWLEDGE / "source_tiers.yaml").read_text(encoding="utf-8") == before
