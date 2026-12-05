"""Discover grade buckets from already-captured sold comps.

A grade is a candidate classification, not a certification or price approval.
No browser requests or pricing writes occur here. Raw, unknown and each exact
grader/grade/tier must remain separate in any future pricing aggregation.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re

from .fingerprints import normalize_text
from .models import SoldComp

_COMPANY = r"psa|bgs|cgc|sgc|ace"
_GRADE = re.compile(
    rf"\b(?P<company>{_COMPANY})[ \-:]*(?:(?:gem\s+(?:mint|mt)|mint|pristine|nm[\- ]?mt)\s+)?"
    r"(?P<grade>10|[1-9](?:\.5)?)(?![\d./-])\b", re.I,
)
_SIGNAL = re.compile(rf"\b(?:{_COMPANY})\b|(?:\b(?:graded|slabbed|slabs?|gem\s+mint)\b)", re.I)
_UNCERTAIN = re.compile(
    r"\b(?:candidate|worthy|potential|regrade|crossgrade|ungraded|raw|not\s+graded|"
    r"not\s+(?:psa|bgs|cgc|sgc|ace)|authentic\s+only|qualifier|"
    r"oc|mc|mk|st|pd|or\s+better)\b|\b(?:or|and)\s+(?:10|[1-9](?:\.5)?)\b|\?", re.I,
)
_TIER = re.compile(r"\b(?:black\s+label|gold\s+label|pristine|perfect)\b", re.I)
_COMPANY_MENTION = re.compile(rf"\b({_COMPANY})(?=\b|\d)", re.I)


@dataclass(frozen=True)
class GradeObservation:
    status: str
    company: str | None = None
    grade: str | None = None
    tier: str | None = None

    @property
    def bucket(self) -> str | None:
        if self.status != "candidate":
            return None
        return f"{self.company}:{self.grade}:{self.tier}"


def observe_grade(comp: SoldComp) -> GradeObservation:
    """Use explicit listing title/condition only, never price or collector number."""
    title = normalize_text(comp.title)
    condition = normalize_text(comp.condition_text)
    text = f"{title} {condition}"
    matches = {(m["company"].upper(), m["grade"]) for m in _GRADE.finditer(text)}
    if not matches:
        return GradeObservation("review" if _SIGNAL.search(text) or _COMPANY_MENTION.search(text) else "no_grade_signal")
    if len(matches) != 1 or _UNCERTAIN.search(text):
        return GradeObservation("review")
    company, grade = next(iter(matches))
    if {m.group(1).upper() for m in _COMPANY_MENTION.finditer(text)} != {company}:
        return GradeObservation("review")
    if company == "PSA" and grade == "9.5":
        return GradeObservation("review")
    tiers = {re.sub(r"\s+", "_", m.group().lower()) for m in _TIER.finditer(text)}
    if len(tiers) > 1:
        return GradeObservation("review")
    tier = next(iter(tiers), "standard")
    if tier != "standard" and (grade != "10" or company not in {"BGS", "CGC"}):
        return GradeObservation("review")
    return GradeObservation("candidate", company, grade, tier)


def group_graded_candidates(comps: list[SoldComp]) -> tuple[dict[str, list[SoldComp]], list[SoldComp]]:
    """Bucket candidates once per listing; conflicting duplicate observations need review."""
    by_id = defaultdict(list)
    review = []
    for comp in comps:
        if not comp.source_listing_id:
            if observe_grade(comp).status != "no_grade_signal":
                review.append(comp)
            continue
        by_id[comp.source_listing_id].append(comp)
    groups = defaultdict(list)
    for rows in by_id.values():
        observations = {observe_grade(row) for row in rows}
        if len(observations) != 1:
            review.extend(rows)
            continue
        observation = next(iter(observations))
        if observation.status == "review":
            review.append(rows[0])
        elif observation.bucket is not None:
            # Conflicting prices, currencies or sale dates cannot be deduplicated
            # into a supposedly reliable sale.
            if len({(r.sold_price, r.currency, r.sold_date, r.title, r.condition_text) for r in rows}) != 1:
                review.extend(rows)
            else:
                groups[observation.bucket].append(rows[0])
    return dict(groups), review
