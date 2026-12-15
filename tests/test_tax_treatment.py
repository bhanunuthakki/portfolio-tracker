"""The one tax classifier: every documented subtype, the name rules, and one shared answer."""

from __future__ import annotations

import pytest

from portfolio_tracker.services.positioning import TaxTreatment, classify_tax_treatment
from portfolio_tracker.services.tax_treatment import tax_treatment_detail

TAXABLE, SHELTERED, UNKNOWN = (
    TaxTreatment.TAXABLE,
    TaxTreatment.TAX_ADVANTAGED,
    TaxTreatment.UNKNOWN,
)

# The `AccountSubtype` enum of Plaid's OpenAPI file (2020-09-14.yml), read on
# 2026-12-14, spelled as Plaid spells it. A new Plaid subtype belongs here.
PLAID: dict[str, str] = {
    "401a": "pretax",
    "401k": "pretax",
    "403B": "pretax",
    "457b": "pretax",
    "529": "unknown",
    "530a": "unknown",
    "auto": "unknown",
    "brokerage": "taxable",
    "business": "unknown",
    "cash isa": "unknown",
    "cash management": "taxable",
    "cd": "taxable",
    "checking": "taxable",
    "commercial": "unknown",
    "commercial line of credit": "unknown",
    "construction": "unknown",
    "consumer": "unknown",
    "credit card": "unknown",
    "crypto exchange": "taxable",
    "ebt": "taxable",
    "education savings account": "unknown",
    "fhsa": "unknown",
    "fixed annuity": "unknown",
    "gic": "unknown",
    "health reimbursement arrangement": "unknown",
    "home equity": "unknown",
    "home equity loan": "unknown",
    "hsa": "hsa",
    "isa": "unknown",
    "ira": "pretax",
    "keogh": "pretax",
    "lif": "pretax",
    "life insurance": "unknown",
    "limited purpose checking": "taxable",
    "line of credit": "unknown",
    "lira": "pretax",
    "loan": "unknown",
    "lrif": "pretax",
    "lrsp": "pretax",
    "money market": "taxable",
    "mortgage": "unknown",
    "mutual fund": "unknown",
    "non-custodial wallet": "taxable",
    "non-taxable brokerage account": "unknown",
    "other": "unknown",
    "other insurance": "unknown",
    "other annuity": "unknown",
    "overdraft": "unknown",
    "paypal": "taxable",
    "payroll": "unknown",
    "pension": "pretax",
    "prediction market": "taxable",
    "prepaid": "taxable",
    "prif": "pretax",
    "profit sharing plan": "pretax",
    "qshr": "unknown",
    "rdsp": "unknown",
    "resp": "unknown",
    "retirement": "pretax",
    "rlif": "pretax",
    "roth": "roth",
    "roth 401k": "roth",
    "roth 403B": "roth",
    "roth 457b": "roth",
    "roth pension": "roth",
    "roth profit sharing plan": "roth",
    "roth thrift savings plan": "roth",
    "rrif": "pretax",
    "rrsp": "pretax",
    "sarsep": "pretax",
    "savings": "taxable",
    "sep ira": "pretax",
    "simple ira": "pretax",
    "sipp": "pretax",
    "stock plan": "taxable",
    "student": "unknown",
    "thrift savings plan": "pretax",
    "tfsa": "unknown",
    "trust": "unknown",
    "ugma": "taxable",
    "utma": "taxable",
    "variable annuity": "unknown",
}

# SnapTrade passes the brokerage's own text through; it publishes no full list.
# First the `raw_type` examples and `plan_type` values in its API file
# (passiv/snaptrade-sdks api.yaml, 2026-12-14), then forms seen from brokerages.
SNAPTRADE: dict[str, str] = {
    "Margin": "unknown",
    "Cash": "unknown",
    "CHECKING": "taxable",
    "CREDIT_CARD": "unknown",
    "ANNUITY": "unknown",
    "MORTGAGE": "unknown",
    "RSU": "taxable",
    "restricted_stock_unit": "taxable",
    "employee_stock_option": "taxable",
    "stock_appreciation_right": "taxable",
    "restricted_stock_award": "taxable",
    "performance_award": "taxable",
    "espp": "taxable",
    "INDIVIDUAL": "taxable",
    "JOINT": "taxable",
    "ROTH_IRA": "roth",
    "TRADITIONAL_IRA": "pretax",
    "SEP_IRA": "pretax",
    "ROLLOVER_IRA": "pretax",
    "401(k)": "pretax",
    "Joint Brokerage": "taxable",
}


@pytest.mark.parametrize(("subtype", "expected"), [*PLAID.items(), *SNAPTRADE.items()])
def test_every_documented_subtype(subtype: str, expected: str) -> None:
    assert tax_treatment_detail("investment", subtype).treatment == expected


@pytest.mark.parametrize(
    ("name", "expected", "confidence"),
    [
        # Shelter markers win over every taxable word.
        ("Individual 401(k)", "pretax", "medium"),
        ("Individual 401k Brokerage", "pretax", "medium"),
        ("Individual Retirement Account", "pretax", "medium"),
        ("Joint Roth Individual", "roth", "medium"),
        ("Self-directed Traditional IRA", "pretax", "medium"),
        ("BrokerageLink", "pretax", "medium"),  # 401(k) window, owner-confirmed
        ("BrokerageLink Roth", "roth", "medium"),
        ("EXAMPLE CORP. 401(K) PLAN", "pretax", "medium"),
        ("Health Savings Account", "hsa", "medium"),
        ("Equity Awards 401k", "pretax", "medium"),
        # No five-way value fits, so the taxable word must not decide.
        ("Non-Taxable Brokerage", "unknown", "low"),
        ("Individual 529 College Savings", "unknown", "low"),
        ("Individual Annuity", "unknown", "low"),
        # Taxable names. An ownership or stock-plan label is weak evidence.
        ("Self-directed", "taxable", "medium"),
        ("Individual ...000", "taxable", "low"),
        ("Joint Tenants", "taxable", "low"),
        ("Equity Awards", "taxable", "low"),
        ("Employee Stock Plan", "taxable", "low"),
        # Account digits and look-alike words are not plan names.
        ("Individual ...529", "taxable", "low"),
        ("Individual ...401", "taxable", "low"),
        ("Rothschild Individual", "taxable", "low"),
        ("Admiral Shares Fund", "unknown", "low"),
        ("Sep 2026 Brokerage", "taxable", "medium"),
        ("Mystery Account", "unknown", "low"),
        ("", "unknown", "low"),
    ],
)
def test_name_rules(name: str, expected: str, confidence: str) -> None:
    detail = tax_treatment_detail("investment", None, name)
    assert (detail.treatment, detail.confidence) == (expected, confidence)


@pytest.mark.parametrize(
    ("subtype", "name", "expected", "evidence"),
    [
        # An explicit subtype wins; "529" is explicit even though it stays unknown.
        ("roth ira", "Self-directed brokerage", "roth", "subtype:roth ira"),
        ("529", "Individual Brokerage", "unknown", "subtype:529"),
        # These subtypes say nothing about tax, so the name decides.
        ("Margin", "Example Roth IRA", "roth", "name:example roth ira"),
        ("Cash", "Individual ...000", "taxable", "name:individual ...000"),
        ("other", "Equity Awards", "taxable", "name:equity awards"),
        # A bank product inside a shelter, and a broker's plain cash sleeve.
        ("cd", "Traditional IRA CD", "pretax", "name:traditional ira cd"),
        ("CHECKING", "Example Spending", "taxable", "subtype:checking"),
    ],
)
def test_subtype_and_name_precedence(subtype: str, name: str, expected: str, evidence: str) -> None:
    detail = tax_treatment_detail("investment", subtype, name)
    assert (detail.treatment, detail.evidence) == (expected, evidence)


def test_legacy_brokerage_type_counts_only_without_a_subtype() -> None:
    assert tax_treatment_detail("brokerage", None, "Example").evidence == "type:brokerage"
    assert tax_treatment_detail("brokerage", "trust", "Example").treatment == "unknown"
    blank = tax_treatment_detail(None, None)
    assert (blank.treatment, blank.evidence, blank.confidence) == ("unknown", None, "low")


@pytest.mark.parametrize("subtype", [*PLAID, *SNAPTRADE, None])
@pytest.mark.parametrize("name", ["Individual", "Individual 401(k)", "Equity Awards", "Example"])
def test_positioning_split_never_disagrees(subtype: str | None, name: str) -> None:
    detail = tax_treatment_detail("investment", subtype, name)
    allowed = {
        "taxable": {TAXABLE},
        "pretax": {SHELTERED},
        "roth": {SHELTERED},
        "hsa": {SHELTERED},
        "unknown": {UNKNOWN, SHELTERED},
    }[detail.treatment]
    assert classify_tax_treatment(subtype, "investment", name) in allowed


@pytest.mark.parametrize(
    ("subtype", "expected"),
    [("529", SHELTERED), ("education savings account", SHELTERED), ("fixed annuity", UNKNOWN)],
)
def test_positioning_keeps_known_shelters_the_five_values_cannot_name(
    subtype: str, expected: TaxTreatment
) -> None:
    assert classify_tax_treatment(subtype, "investment", None) is expected
