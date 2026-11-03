"""Form A rule pack (ADR-012), the deterministic completeness checklist, and the Form B notice."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .models import Deficiency, Filing


@dataclass(frozen=True)
class RuleCode:
    code: str
    title: str
    article: str
    rectifiable: bool
    notice: str | None


@dataclass(frozen=True)
class RulePack:
    version: str
    rectification_days: int
    codes: dict[str, RuleCode]

    @classmethod
    def from_yaml(cls, path: Path) -> RulePack:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        codes = {
            code: RuleCode(code, spec["title"], spec["article"], bool(spec["rectifiable"]), spec.get("notice"))
            for code, spec in doc["codes"].items()
        }
        return cls(doc["version"], int(doc["rectification_days"]), codes)

    @property
    def rectifiable(self) -> frozenset[str]:
        return frozenset(code for code, rule in self.codes.items() if rule.rectifiable)


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def run_checklist(filing: Filing) -> list[Deficiency]:
    """Article 7 requirements a rule can decide. Judging whether free text is sufficient is left to the model."""

    def found(code: str, field: str, detail: str) -> None:
        findings.append(Deficiency(code=code, field=field, detail=detail, source="rule"))

    findings: list[Deficiency] = []
    parties = {"claimant": filing.claimant, "defendant": filing.defendant}
    missing = [f"{role}.{attr}" for role, party in parties.items() for attr in ("name", "address", "country")
               if _blank(getattr(party, attr))]
    if missing:
        found("D01", ", ".join(missing), "Party details are incomplete.")
    if filing.principal_amount is None or filing.principal_amount <= 0 or _blank(filing.currency):
        found("D02", "principal_amount, currency", "No positive principal amount with a currency.")
    interest = filing.interest
    if interest.demanded and ((interest.rate_percent is None and _blank(interest.basis)) or interest.from_date is None):
        found("D03", "interest", "Interest is claimed without a rate or legal basis, or without a start date.")
    if _blank(filing.claim_description):
        found("D04", "claim_description", "The cause of action is not described.")
    if _blank(filing.evidence_description):
        found("D05", "evidence_description", "The evidence is not described.")
    if _blank(filing.jurisdiction_ground):
        found("D06", "jurisdiction_ground", "No ground of jurisdiction is given.")
    if not filing.declaration_signed or filing.signed_on is None:
        found("D07", "declaration", "The declaration is not signed and dated.")
    countries = {filing.claimant.country, filing.defendant.country}
    if None not in countries and countries == {filing.court_country}:
        found("X01", "claimant.country, defendant.country",
              "Both parties are domiciled in the court's Member State, so the case may not be cross-border.")
    return findings


def _items(codes: list[str], rules: RulePack) -> str:
    return "\n".join(f"- {rules.codes[c].notice} ({rules.codes[c].article})" for c in sorted(codes))


def render_form_b(template: str, *, case_id: str, court: str, codes: list[str], rules: RulePack) -> str:
    return template.format(case_id=case_id, court=court, days=rules.rectification_days, items=_items(codes, rules))


def render_form_d(template: str, *, case_id: str, court: str, codes: list[str], rules: RulePack,
                  form_b_date: str) -> str:
    """The rejection drafted from the case record: no model writes any of it."""
    return template.format(case_id=case_id, court=court, days=rules.rectification_days, form_b_date=form_b_date,
                           items=_items(codes, rules))
