"""The one account tax classifier: provider fields to the five-way treatment.

Every consumer reads this result. ``services.positioning`` derives its coarser
Taxable / Retirement display split from it, and ``services.account_tax`` puts an
owner choice on top of it. Do not add a second rule set elsewhere.

Order of evidence:

1. a documented provider subtype (``_SUBTYPE_RULES``);
2. an undocumented provider subtype, read with the text rules;
3. the account name, read with the same text rules, only when the subtype says
   nothing about tax;
4. a bank-account subtype, then the legacy ``brokerage`` type.

A kind of account that none of the five values describes (a 529 plan, an
annuity) stays ``unknown``; it never gets a guess.
"""

from __future__ import annotations

import re
from typing import Final

from pydantic import BaseModel

# Display order. The SC-1 enum used by every `/api/v1` resource.
TAX_TREATMENTS: Final[tuple[str, ...]] = ("taxable", "pretax", "roth", "hsa", "unknown")


class TaxTreatmentDetail(BaseModel):
    """The SC-1 detailed tax treatment plus its evidence trail.

    ``evidence`` names the account field and value that decided the treatment
    (``subtype:roth ira``, ``name:brokeragelink``, ``owner_choice:taxable``).
    ``confidence`` is ``high`` for an owner choice or an explicit subtype,
    ``medium`` for a name, type, or bank-account signal, and ``low`` for an
    ownership label with no shelter marker or an ``unknown`` treatment.
    """

    treatment: str
    evidence: str | None
    confidence: str


# Plaid's documented investment subtypes, its depository subtypes, and the
# account and plan types in SnapTrade's API specification. Keys are normalized
# with `_normalize`. `unknown` here is a decision: the provider named the
# account, and none of the five values describes its tax rules.
_SUBTYPE_RULES: Final[dict[str, tuple[str, str]]] = {
    # US retirement plans
    "401a": ("pretax", "high"),
    "401k": ("pretax", "high"),
    "403b": ("pretax", "high"),
    "457b": ("pretax", "high"),
    "ira": ("pretax", "high"),
    "keogh": ("pretax", "high"),
    "pension": ("pretax", "high"),
    "profit sharing plan": ("pretax", "high"),
    "retirement": ("pretax", "high"),
    "sarsep": ("pretax", "high"),
    "sep": ("pretax", "high"),
    "sep ira": ("pretax", "high"),
    "simple": ("pretax", "high"),
    "simple ira": ("pretax", "high"),
    "thrift savings plan": ("pretax", "high"),
    "roth": ("roth", "high"),
    "roth 401k": ("roth", "high"),
    "roth 403b": ("roth", "high"),
    "roth 457b": ("roth", "high"),
    "roth pension": ("roth", "high"),
    "roth profit sharing plan": ("roth", "high"),
    "roth thrift savings plan": ("roth", "high"),
    "hsa": ("hsa", "high"),
    # Canadian and UK retirement plans with untaxed contributions
    "lif": ("pretax", "high"),
    "lira": ("pretax", "high"),
    "lrif": ("pretax", "high"),
    "lrsp": ("pretax", "high"),
    "prif": ("pretax", "high"),
    "rlif": ("pretax", "high"),
    "rrif": ("pretax", "high"),
    "rrsp": ("pretax", "high"),
    "sipp": ("pretax", "high"),
    # No tax shelter
    "brokerage": ("taxable", "high"),
    "crypto exchange": ("taxable", "medium"),
    "non custodial wallet": ("taxable", "medium"),
    "prediction market": ("taxable", "medium"),
    "stock plan": ("taxable", "medium"),
    "ugma": ("taxable", "medium"),
    "utma": ("taxable", "medium"),
    # SnapTrade stock-plan types
    "rsu": ("taxable", "medium"),
    "restricted stock unit": ("taxable", "medium"),
    "restricted stock award": ("taxable", "medium"),
    "employee stock option": ("taxable", "medium"),
    "stock appreciation right": ("taxable", "medium"),
    "performance award": ("taxable", "medium"),
    "espp": ("taxable", "medium"),
    # Known kinds that no five-way value describes
    "529": ("unknown", "low"),
    "530a": ("unknown", "low"),
    "education savings account": ("unknown", "low"),
    "health reimbursement arrangement": ("unknown", "low"),
    "non taxable brokerage account": ("unknown", "low"),
    "cash isa": ("unknown", "low"),
    "isa": ("unknown", "low"),
    "fhsa": ("unknown", "low"),
    "rdsp": ("unknown", "low"),
    "resp": ("unknown", "low"),
    "tfsa": ("unknown", "low"),
    "annuity": ("unknown", "low"),
    "fixed annuity": ("unknown", "low"),
    "variable annuity": ("unknown", "low"),
    "other annuity": ("unknown", "low"),
    "life insurance": ("unknown", "low"),
    "other insurance": ("unknown", "low"),
    "gic": ("unknown", "low"),
    # Debts and payroll records, which are not assets
    "auto": ("unknown", "low"),
    "business": ("unknown", "low"),
    "commercial": ("unknown", "low"),
    "commercial line of credit": ("unknown", "low"),
    "construction": ("unknown", "low"),
    "consumer": ("unknown", "low"),
    "credit card": ("unknown", "low"),
    "home equity": ("unknown", "low"),
    "home equity loan": ("unknown", "low"),
    "line of credit": ("unknown", "low"),
    "loan": ("unknown", "low"),
    "mortgage": ("unknown", "low"),
    "overdraft": ("unknown", "low"),
    "payroll": ("unknown", "low"),
    "student": ("unknown", "low"),
}

# Sheltered kinds inside the `unknown` group: the five-way value cannot name
# them, but the coarse positioning split still knows they are tax-advantaged.
_SHELTERED_UNKNOWN_SUBTYPES: Final[frozenset[str]] = frozenset(
    {
        "529",
        "530a",
        "education savings account",
        "health reimbursement arrangement",
        "non taxable brokerage account",
        "cash isa",
        "isa",
        "fhsa",
        "rdsp",
        "resp",
        "tfsa",
    }
)

# Subtypes that describe something other than tax. SnapTrade's Cash and Margin
# say whether the account can borrow, and every IRA is a cash account. The
# account name decides, and `unknown` stands when the name is silent too.
_UNINFORMATIVE_SUBTYPES: Final[frozenset[str]] = frozenset(
    {"", "other", "cash", "margin", "investment", "mutual fund", "qshr", "trust"}
)

# Bank accounts, including the cash sleeves a broker reports (Robinhood
# "Spending" arrives as CHECKING). Taxable unless the name shows a shelter,
# as for an IRA certificate of deposit.
_BANK_SUBTYPES: Final[frozenset[str]] = frozenset(
    {
        "cash management",
        "cd",
        "checking",
        "ebt",
        "limited purpose checking",
        "money market",
        "paypal",
        "prepaid",
        "savings",
    }
)

# Text rules for undocumented subtypes and for names, first match wins. Shelter
# markers come before every taxable word, so "Individual 401(k)" and
# "Individual Retirement Account" stay pretax. `low` marks an ownership label:
# it shows who owns the account and is taxable only because no shelter is named.
_TEXT_RULES: Final[tuple[tuple[str, str, re.Pattern[str]], ...]] = (
    ("roth", "", re.compile(r"\broth(?!schild)")),
    ("hsa", "", re.compile(r"\bhsa\b|\bhealth savings\b")),
    (
        "unknown",
        "",
        re.compile(
            r"\b529\b|\b530a\b|\bcoverdell\b|\beducation(?:al)? savings\b|\bcollege savings\b"
            r"|\btfsa\b|\bfhsa\b|\bresp\b|\brdsp\b|\bisa\b|\bannuity\b|\blife insurance\b"
            r"|\bnon ?taxable\b|\btax (?:exempt|free)\b|\bhealth reimbursement\b"
        ),
    ),
    (
        "pretax",
        "",
        re.compile(
            r"\b401 ?[ak]\b|\b403 ?b\b|\b457 ?b\b|\bira\b|\bretirement\b"
            r"|\bbrokerage ?link\b|\brollover\b|\bpension\b|\bkeogh\b|\bsep plan\b|\bsarsep\b"
            r"|\btsp\b|\bthrift savings\b|\bprofit sharing\b|\bdeferred comp(?:ensation)?\b"
            r"|\brrsp\b|\brrif\b|\blira\b|\bsipp\b"
        ),
    ),
    ("taxable", "", re.compile(r"\bbrokerage\b|\bself directed\b|\btaxable\b")),
    (
        "taxable",
        "low",
        re.compile(
            r"\bindividual\b|\bjoint\b|\bjtwros\b|\bcommunity property\b|\bugma\b|\butma\b"
            r"|\b(?:equity|stock) awards?\b|\bstock plan\b|\bstock options?\b|\brsus?\b"
            r"|\brestricted stock\b|\bespp\b|\bemployee stock\b"
        ),
    ),
)

# A masked account number in a name ("Individual ...529") is not a plan type.
_MASKED_NUMBER: Final[re.Pattern[str]] = re.compile(
    r"(?:\.{2,}|…|[*•·#]+|\bx{2,}|\bending in)\s*\d+"
)


def _normalize(value: str | None) -> str:
    """Lowercase words separated by one space; ``ROTH_IRA`` and ``401(k)`` included."""
    text = _MASKED_NUMBER.sub(" ", (value or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _read_text(text: str, confidence: str, evidence: str) -> TaxTreatmentDetail | None:
    for treatment, rule_confidence, pattern in _TEXT_RULES:
        if pattern.search(text):
            level = "low" if treatment == "unknown" else rule_confidence or confidence
            return TaxTreatmentDetail(treatment=treatment, evidence=evidence, confidence=level)
    return None


def tax_treatment_detail(
    account_type: str | None, subtype: str | None, name: str | None = None
) -> TaxTreatmentDetail:
    """Map an account's provider fields to the five-way treatment, with evidence."""
    raw_subtype = (subtype or "").strip().lower()
    raw_type = (account_type or "").strip().lower()
    raw_name = (name or "").strip().lower()
    key = _normalize(subtype)
    subtype_evidence = f"subtype:{raw_subtype}"

    rule = _SUBTYPE_RULES.get(key)
    if rule is not None:
        treatment, confidence = rule
        return TaxTreatmentDetail(
            treatment=treatment, evidence=subtype_evidence, confidence=confidence
        )
    if key not in _UNINFORMATIVE_SUBTYPES and key not in _BANK_SUBTYPES:
        read = _read_text(key, "high", subtype_evidence)
        if read is not None:
            return read
    read = _read_text(_normalize(name), "medium", f"name:{raw_name}")
    if read is not None:
        return read
    if key in _BANK_SUBTYPES:
        return TaxTreatmentDetail(
            treatment="taxable", evidence=subtype_evidence, confidence="medium"
        )
    if not raw_subtype and raw_type == "brokerage":
        return TaxTreatmentDetail(
            treatment="taxable", evidence=f"type:{raw_type}", confidence="medium"
        )
    evidence = subtype_evidence if raw_subtype else (f"type:{raw_type}" if raw_type else None)
    return TaxTreatmentDetail(treatment="unknown", evidence=evidence, confidence="low")


def is_sheltered(detail: TaxTreatmentDetail) -> bool | None:
    """Whether the account sits in a tax shelter; None when the evidence does not say."""
    if detail.treatment == "taxable":
        return False
    if detail.treatment != "unknown":
        return True
    field, _, value = (detail.evidence or "").partition(":")
    if field == "subtype" and _normalize(value) in _SHELTERED_UNKNOWN_SUBTYPES:
        return True
    return None
