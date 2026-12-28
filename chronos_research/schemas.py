"""Pydantic models. Every agent task returns one of these (output_pydantic), never free text.

Models the agents fill are small on purpose (free models handle short schemas better); code adds
everything it can compute itself (tiers, snapshots, excerpts, hashes, ids).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

Mode = Literal["gap-fill", "deep-dive", "verify-fix"]
Focus = Literal["all", "islamic", "prophets"]
Want = Literal["events", "figures", "cities", "documents", "images", "borders"]
RecordKind = Literal["event", "figure", "city", "document"]
Certainty = Literal["high", "medium", "low"]

PERIOD_RE = re.compile(r"^\s*(-?\d{1,4})\s*(?:–|-|—|to|\.\.)\s*(-?\d{1,4})\s*$")


def parse_period(text: str) -> tuple[int, int]:
    """'750–950' -> (750, 950). BCE years are negative ('-500–-250'). No year 0."""
    t = str(text).replace("−", "-")
    m = PERIOD_RE.match(t)
    if not m:
        raise ValueError(f"period must look like '750–950', got {text!r}")
    a, b = int(m.group(1)), int(m.group(2))
    if a == 0 or b == 0:
        raise ValueError("there is no year 0")
    if a > b:
        raise ValueError("period start is after its end")
    return a, b


# ---------------------------------------------------------------- brief


class ResearchBrief(BaseModel):
    """The single input that starts every run (saved as briefs/<id>.yaml)."""
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,80}$")
    mode: Mode = "gap-fill"
    region: str
    period: str
    focus: Focus = "all"
    want: list[Want] = Field(default_factory=lambda: ["events", "figures", "cities", "documents", "images"])
    max_records: int = Field(default=50, ge=1, le=50)
    budget_usd: float = Field(default=0, ge=0)
    sources_prefer: list[str] = Field(default_factory=lambda: ["wikidata", "iranica", "openiti", "pleiades"])
    sources_exclude: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=lambda: ["en", "ar"])
    question: Optional[str] = None
    target_records: list[str] = Field(default_factory=list)
    # where the brief came from: heatmap | question | issue | record | cli | nightly | eval
    origin: str = "cli"
    issue_url: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @field_validator("period")
    @classmethod
    def _period(cls, v: str) -> str:
        a, b = parse_period(v)
        return f"{a}–{b}"

    @model_validator(mode="after")
    def _modes(self) -> "ResearchBrief":
        if self.mode == "verify-fix" and not self.target_records:
            raise ValueError("verify-fix briefs need target_records (e.g. figures/al-mansur)")
        return self

    @property
    def start(self) -> int:
        return parse_period(self.period)[0]

    @property
    def end(self) -> int:
        return parse_period(self.period)[1]

    @property
    def cell(self) -> str:
        return f"{self.region} × {self.period}"


# ---------------------------------------------------------------- planner


class PlanQuestion(BaseModel):
    kind: Literal["event", "figure", "city", "document", "image"]
    question: str
    sub_cell: str = Field(default="", description="Which sub-period label this question belongs to, e.g. '750–850'")


class Plan(BaseModel):
    questions: list[PlanQuestion] = Field(default_factory=list)
    notes: str = ""


# ---------------------------------------------------------------- research


class Evidence(BaseModel):
    """One source for one claim. The agent gives url and quote; code fills the rest."""
    url: str
    quote: str
    snapshot_path: Optional[str] = None
    snapshot_sha256: Optional[str] = None
    excerpt: Optional[str] = None
    archive_url: Optional[str] = None
    retrieved_at: Optional[str] = None
    source_tier: Optional[int] = None
    found_by: Literal["researcher", "verifier"] = "researcher"
    quote_found: Optional[bool] = None


class ClaimDraft(BaseModel):
    """What a researcher agent returns for one fact."""
    subject: str = Field(description="Name of the person, event, city or document in English")
    subject_qid: Optional[str] = Field(default=None, description="Wikidata QID like Q1530 if known")
    kind: RecordKind
    field: str = Field(description="One of: title, when, start, end, born, died, reign.start, reign.end, founded, place, role, summary")
    value: str = Field(description="The value as the source states it, e.g. '762' or 'Baghdad'")
    url: str = Field(description="URL of the page the quote comes from (must be a page a tool returned)")
    quote: str = Field(description="Exact words copied from that page that support the value (12-600 characters)")


class ClaimList(BaseModel):
    claims: list[ClaimDraft] = Field(default_factory=list)
    notes: str = ""


class ResearchResult(BaseModel):
    keep: list[str] = Field(default_factory=list, description="QIDs of candidates to keep, most important first")
    claims: list[ClaimDraft] = Field(default_factory=list)
    notes: str = ""


class Claim(BaseModel):
    id: str
    subject: str
    subject_qid: Optional[str] = None
    kind: RecordKind
    field: str
    value: str
    evidence: list[Evidence]
    sub_cell: str = ""
    researcher_model: str = ""
    coords: Optional[tuple[float, float]] = None  # lon, lat from Wikidata P625 (code)
    label_ar: Optional[str] = None  # Wikidata Arabic label (code)
    rejected_reason: Optional[str] = None  # set by deterministic checks before the verifier


# ---------------------------------------------------------------- verify


class VerdictDraft(BaseModel):
    """What the verifier agent returns for one claim."""
    claim_id: str
    verdict: Literal["confirmed", "rejected", "uncertain"]
    certainty: Certainty = "medium"
    second_url: Optional[str] = Field(default=None, description="URL of an independent second source, if found")
    second_quote: Optional[str] = Field(default=None, description="Exact supporting words from the second source")
    note: str = ""


class VerdictList(BaseModel):
    verdicts: list[VerdictDraft] = Field(default_factory=list)


class VerifiedClaim(BaseModel):
    claim: Claim
    verdict: Literal["confirmed", "rejected", "uncertain"]
    certainty: Certainty
    note: str = ""
    verifier_model: str = ""
    checks: dict[str, str] = Field(default_factory=dict)  # deterministic check -> "pass" / reason


# ---------------------------------------------------------------- conflicts


class ConflictValue(BaseModel):
    value: str
    claim_ids: list[str]
    urls: list[str]
    best_tier: int


class Conflict(BaseModel):
    id: str
    subject: str
    field: str
    values: list[ConflictValue]
    chosen: Optional[str] = None
    status: Literal["resolved", "disputed"] = "disputed"
    rationale: str = ""
    resolved_by: str = ""  # "tier rule (code)", "conflict resolver + tier rule", or a person's name


class ResolutionDraft(BaseModel):
    conflict_id: str
    chosen: Optional[str] = Field(default=None, description="The best-supported value, or null when sources are equally strong")
    rationale: str


class ResolutionList(BaseModel):
    resolutions: list[ResolutionDraft] = Field(default_factory=list)


# ---------------------------------------------------------------- translate


class Translation(BaseModel):
    record_id: str
    name_ar: str
    summary_ar: str
    uncertain_terms: list[str] = Field(default_factory=list)


class TranslationList(BaseModel):
    translations: list[Translation] = Field(default_factory=list)


# ---------------------------------------------------------------- images


class ImageCandidate(BaseModel):
    file: str
    page_url: str
    thumb_url: str
    license_name: str
    license_url: Optional[str] = None
    credit: str
    subject_table: Literal["figures", "events", "documents", "polities"]
    subject_id: str
    caption_en: str
    caption_ar: str = ""
    blocked_reason: Optional[str] = None


class ImagePick(BaseModel):
    file: str
    subject_id: str
    caption_en: str
    caption_ar: str


class ImagePickList(BaseModel):
    picks: list[ImagePick] = Field(default_factory=list)


# ---------------------------------------------------------------- package


class ManagerReview(BaseModel):
    """What the Research Manager agent returns. It can only add blockers and raise the risk."""
    summary: str
    risk_score: int = Field(ge=0, le=100)
    extra_blockers: list[str] = Field(default_factory=list)


class RecordChange(BaseModel):
    table: Literal["events", "figures", "documents", "images", "sources"]
    op: Literal["add", "edit"]
    record: dict
    before: Optional[dict] = None
    evidence: list[dict] = Field(default_factory=list)
    disputed: list[dict] = Field(default_factory=list)
    verdicts: list[dict] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)


class ChangeSet(BaseModel):
    id: str
    brief_id: str
    run_id: str
    cell: str
    mode: Mode
    changes: list[RecordChange] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    summary: str = ""
    risk_score: int = 0
    blockers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    held_back: list[dict] = Field(default_factory=list)  # records that failed a check, with reasons
    stats: dict = Field(default_factory=dict)
    providers_used: list[str] = Field(default_factory=list)
    cost_usd: float = 0.0
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def count(self, table: str | None = None) -> int:
        return sum(1 for c in self.changes if table is None or c.table == table)


# ---------------------------------------------------------------- eval


class EvalAnswer(BaseModel):
    case_id: str
    value: str
    url: str
    quote: str


class EvalAnswers(BaseModel):
    answers: list[EvalAnswer] = Field(default_factory=list)
