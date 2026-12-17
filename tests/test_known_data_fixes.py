"""Regression tests for the known provider-data defects fixed in code.

Each test reproduces one observed live pattern with synthetic rows:

* duplicate ``transfer`` and ``fee`` rows next to an explicit ACATS row;
* a transfer described exactly as "contribution";
* provider-unresolved decisions with one provable economic reading;
* an owner-ruled zero-value flow-through account;
* two distinct accounts at one broker connected through two aggregators;
* rows that Plaid withdraws after it delivered them;
* share changes that no recorded trade explains.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import holding, label_carrying, transaction
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from portfolio_tracker.models import (
    Account,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceEvent,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    Security,
    StockSplit,
)
from portfolio_tracker.plaid_client import PlaidInvestmentTransaction
from portfolio_tracker.provider_delivery import build_provider_delivery_metadata
from portfolio_tracker.services import external_flow_ledger, owner_rulings
from portfolio_tracker.services import performance as performance_service
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    record_account_valuation_observation,
)
from portfolio_tracker.services.cashflow_source_coverage import assess_cashflow_source_coverage
from portfolio_tracker.services.data_quality import (
    OVERLAPPING_BROKER_CONNECTIONS,
    OWNER_RULING_CONTRADICTED,
    PROVIDER_WITHDRAWN_TRANSACTIONS,
    UNEXPLAINED_SHARE_CHANGE,
    UNEXPLAINED_SHARE_CHANGE_MIN_VALUE,
    _find_contradicted_owner_rulings,  # pyright: ignore[reportPrivateUsage]
    _find_overlapping_broker_connections,  # pyright: ignore[reportPrivateUsage]
    _find_unexplained_share_changes,  # pyright: ignore[reportPrivateUsage]
    _find_withdrawn_provider_rows,  # pyright: ignore[reportPrivateUsage]
    finding_key,
)
from portfolio_tracker.services.external_flow_ledger import (
    ExternalFlowEntry,
    _rule_resolution_mismatches,  # pyright: ignore[reportPrivateUsage]
    build_external_flow_ledger,
    classify_transaction_cashflow,
    superseded_share_transfer_ids,
)
from portfolio_tracker.services.owner_rulings import (
    AccountInceptionRuling,
    ZeroValueFlowThroughRuling,
    build_zero_value_date_rules,
    inception_ruling_contradictions,
    zero_value_account_ids,
    zero_value_ruling_contradictions,
)
from portfolio_tracker.services.performance import (
    _complete_account_valuations_by_date,  # pyright: ignore[reportPrivateUsage]
    compute_performance_series,
)
from portfolio_tracker.services.provider_decision_rules import RuleResolution, resolve
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    persist_provider_account_attestation,
)
from portfolio_tracker.services.provider_withdrawals import record_withdrawn_record_ids

START = date(2026, 5, 1)
END = date(2026, 5, 31)
ACATS_DAY = date(2026, 5, 13)
CAPTURED = datetime(2026, 6, 1, tzinfo=UTC)


def _account(
    session: Session,
    suffix: str,
    *,
    institution: str | None = None,
    source: str = "plaid",
    mask: str | None = None,
) -> Account:
    item = Item(
        source=source,
        plaid_item_id=f"item-{suffix}",
        institution_name=institution or f"Broker {suffix}",
        is_data_active=True,
    )
    session.add(item)
    session.flush()
    account = Account(
        item_id=item.item_id,
        plaid_account_id=f"account-{suffix}",
        name=f"Account {suffix}",
        type="investment",
        mask=mask,
    )
    session.add(account)
    session.flush()
    return account


def _security(session: Session, ticker: str) -> Security:
    security = Security(plaid_security_id=f"security-{ticker}", ticker=ticker, type="etf")
    session.add(security)
    session.flush()
    return security


def _snapshot(
    session: Session, account: Account, security: Security, day: date, value: str = "1000"
) -> None:
    session.add(
        HoldingSnapshot(
            snapshot_date=day,
            account_id=account.account_id,
            security_id=security.security_id,
            quantity=Decimal(10),
            institution_value=Decimal(value),
        )
    )


def _row(
    tx_id: str,
    account: Account,
    *,
    type_: str,
    subtype: str | None,
    on: date = ACATS_DAY,
    quantity: str = "0",
    amount: str = "0",
    security: Security | None = None,
    name: str | None = None,
) -> InvestmentTransaction:
    return InvestmentTransaction(
        plaid_investment_transaction_id=tx_id,
        account_id=account.account_id,
        security_id=security.security_id if security is not None else None,
        date=on,
        name=name,
        quantity=Decimal(quantity),
        amount=Decimal(amount),
        type=type_,
        subtype=subtype,
        currency="USD",
    )


# --- Issue 1: duplicate transfer and fee rows next to an ACATS row ------------


def test_superseded_rows_are_exact_duplicates_of_an_acats_row(session: Session):
    sender = _account(session, "sender")
    receiver = _account(session, "receiver")
    vti = _security(session, "VTI")
    rows = [
        _row(
            "acats-out",
            sender,
            type_="cash",
            subtype="external_asset_transfer_out",
            quantity="-10",
            security=vti,
        ),
        _row(
            "dup-transfer",
            sender,
            type_="transfer",
            subtype="transfer",
            quantity="-10",
            security=vti,
            name="Completed outgoing transfer",
        ),
        _row(
            "acats-in",
            receiver,
            type_="cash",
            subtype="external_asset_transfer_in",
            quantity="10",
            security=vti,
        ),
        _row(
            "dup-fee",
            receiver,
            type_="fee",
            subtype="fee",
            on=date(2026, 5, 16),
            quantity="10",
            amount="3000",
            security=vti,
            name="fee - TRANSFER IN",
        ),
        # Not duplicates: a different share count, a date outside five days,
        # and a transfer on another day.
        _row(
            "fee-other-qty",
            receiver,
            type_="fee",
            subtype="fee",
            quantity="3",
            amount="9",
            security=vti,
        ),
        _row(
            "fee-far",
            receiver,
            type_="fee",
            subtype="fee",
            on=date(2026, 5, 25),
            quantity="10",
            amount="9",
            security=vti,
        ),
        _row(
            "transfer-other-day",
            sender,
            type_="transfer",
            subtype="transfer",
            on=date(2026, 5, 14),
            quantity="-10",
            security=vti,
        ),
    ]

    assert superseded_share_transfer_ids(rows) == frozenset({"dup-transfer", "dup-fee"})
    assert superseded_share_transfer_ids([r for r in rows if r.type != "cash"]) == frozenset()


def test_performance_uses_the_ledger_supersession_rule():
    assert (
        performance_service.superseded_share_transfer_ids
        is external_flow_ledger.superseded_share_transfer_ids
    )


def test_duplicate_outgoing_transfer_no_longer_leaves_an_external_outflow(session: Session):
    sender = _account(session, "sender")
    receiver = _account(session, "receiver")
    vti = _security(session, "VTI")
    session.add_all(
        [
            _row(
                "acats-out",
                sender,
                type_="cash",
                subtype="external_asset_transfer_out",
                quantity="-10",
                security=vti,
            ),
            _row(
                "dup-transfer",
                sender,
                type_="transfer",
                subtype="transfer",
                quantity="-10",
                security=vti,
                name="Completed outgoing transfer",
            ),
            _row(
                "acats-in",
                receiver,
                type_="cash",
                subtype="external_asset_transfer_in",
                quantity="10",
                security=vti,
            ),
            _row(
                "dup-fee",
                receiver,
                type_="fee",
                subtype="fee",
                on=date(2026, 5, 15),
                quantity="10",
                amount="3000",
                security=vti,
                name="fee - TRANSFER IN",
            ),
        ]
    )
    session.commit()

    ledger = build_external_flow_ledger(
        session, START, END, account_ids=frozenset({sender.account_id, receiver.account_id})
    )

    assert ledger.issues == ()
    assert [e for e in ledger.entries if e.classification != "internal"] == []


# --- Issue 4a: a transfer described as "contribution" -------------------------


def test_transfer_named_contribution_is_an_external_inflow():
    decision = classify_transaction_cashflow(
        "transfer", "transfer", Decimal(500), name="Contribution"
    )
    assert decision is not None
    assert decision.classification == "external_in"
    assert decision.signed_external_amount == Decimal(500)
    assert decision.rule == "name.transfer_contribution"

    other = classify_transaction_cashflow(
        "transfer", "transfer", Decimal(500), name="Contribution reversal"
    )
    assert other is not None and other.rule == "subtype.transfer.plaid_sign"


# --- Issue 4: provider-unresolved decisions with one provable reading ---------


def _capture(
    account: Account,
    transactions: tuple[PlaidInvestmentTransaction, ...],
    securities: dict[str, int] | None = None,
) -> ProviderAccountTransactionCapture:
    delivery = build_provider_delivery_metadata(
        provider="plaid",
        source_format="plaid_investment_transactions_api",
        parser_version="plaid_investment_tx.v1",
        requested_start_date=START,
        requested_end_date=END,
        page_count=1,
        provider_reported_total=len(transactions),
        record_ids=[tx.plaid_investment_transaction_id for tx in transactions],
        normalized_records=[tx.model_dump(mode="json") for tx in transactions],
    )
    return ProviderAccountTransactionCapture(
        account_id=account.account_id,
        provider_account_id=account.plaid_account_id,
        coverage_start=START,
        coverage_end=END,
        delivery=delivery,
        transactions=transactions,
        security_ids_by_provider_id=securities or {},
        captured_at=CAPTURED,
        provider_history_gaps=(),
        broker_archive_coverage_basis="provider_explicit_full_range",
    )


def _deliver(
    session: Session,
    account: Account,
    tx_id: str,
    *,
    type_: str,
    subtype: str | None,
    on: date = ACATS_DAY,
    amount: str = "0",
    quantity: str = "0",
    name: str = "Provider activity",
    security: Security | None = None,
) -> None:
    """Store one provider row and record its provenance as sync does."""
    source = PlaidInvestmentTransaction(
        plaid_investment_transaction_id=tx_id,
        plaid_account_id=account.plaid_account_id,
        plaid_security_id=security.plaid_security_id if security is not None else None,
        date=on,
        name=name,
        quantity=Decimal(quantity),
        amount=Decimal(amount),
        type=type_,
        subtype=subtype,
        currency="USD",
    )
    session.add(
        _row(
            tx_id,
            account,
            type_=type_,
            subtype=subtype,
            on=on,
            quantity=quantity,
            amount=amount,
            security=security,
            name=name,
        )
    )
    session.flush()
    securities = (
        {security.plaid_security_id: security.security_id} if security is not None else None
    )
    persist_provider_account_attestation(session, _capture(account, (source,), securities))
    session.flush()


def _assumption(session: Session) -> list[str | None]:
    return [
        decision.assumption_code
        for decision in session.scalars(select(CashFlowReconciliationDecision))
        if decision.resolution_kind == "unresolved"
    ]


def test_contribution_rule_resolves_provider_gap_and_ledger_books_the_inflow(
    session: Session,
):
    account = _account(session, "feeder")
    _deliver(
        session,
        account,
        "contrib-1",
        type_="transfer",
        subtype="transfer",
        amount="500",
        name="Contribution",
    )
    assert _assumption(session) == ["provider_transfer_classification_unresolved"]
    session.commit()
    universe = frozenset({account.account_id})

    ledger = build_external_flow_ledger(session, START, END, account_ids=universe)

    assert ledger.issues == ()
    assert [(r.rule, r.classification) for r in ledger.rule_resolutions] == [
        ("contribution_inflow", "external_in")
    ]
    assert [(e.transaction_id, e.signed_external_amount) for e in ledger.entries] == [
        ("contrib-1", Decimal(500))
    ]
    coverage = assess_cashflow_source_coverage(session, START, END, account_ids=universe)
    assert coverage.accounts[0].uncovered_ranges == ()


def test_zero_economics_rule_closes_an_empty_provider_row(session: Session):
    account = _account(session, "empty")
    _deliver(session, account, "empty-1", type_="cash", subtype="deposit")
    assert _assumption(session) == ["provider_external_cash_amount_zero"]
    session.commit()

    ledger = build_external_flow_ledger(
        session, START, END, account_ids=frozenset({account.account_id})
    )

    assert ledger.issues == ()
    assert [r.rule for r in ledger.rule_resolutions] == ["zero_economics"]
    assert all(entry.signed_external_amount == 0 for entry in ledger.entries)


def test_paired_in_kind_rule_requires_the_opposite_leg_inside_the_universe(
    session: Session,
):
    sender = _account(session, "sender")
    receiver = _account(session, "receiver")
    vti = _security(session, "VTI")
    _deliver(
        session,
        sender,
        "acats-out",
        type_="cash",
        subtype="external_asset_transfer_out",
        quantity="-10",
        security=vti,
    )
    _deliver(
        session,
        receiver,
        "acats-in",
        type_="cash",
        subtype="external_asset_transfer_in",
        quantity="10",
        security=vti,
    )
    assert _assumption(session) == ["provider_in_kind_requires_reconciliation"] * 2
    session.commit()

    both = build_external_flow_ledger(
        session, START, END, account_ids=frozenset({sender.account_id, receiver.account_id})
    )
    assert both.issues == ()
    assert sorted(r.record_transaction_id for r in both.rule_resolutions) == [
        "acats-in",
        "acats-out",
    ]
    assert {r.rule for r in both.rule_resolutions} == {"paired_in_kind_transfer"}
    coverage = assess_cashflow_source_coverage(
        session, START, END, account_ids=frozenset({sender.account_id, receiver.account_id})
    )
    assert [account.uncovered_ranges for account in coverage.accounts] == [(), ()]

    # Without the receiving account, the pair is unproven: fail closed.
    alone = build_external_flow_ledger(
        session, START, END, account_ids=frozenset({sender.account_id})
    )
    assert alone.rule_resolutions == ()
    assert "provenance_current_decision_unresolved" in {i.code for i in alone.issues}


def test_rule_never_overrides_a_non_provider_unresolved_decision(session: Session):
    account = _account(session, "feeder")
    _deliver(
        session,
        account,
        "contrib-1",
        type_="transfer",
        subtype="transfer",
        amount="500",
        name="Contribution",
    )
    event = session.scalars(select(CashFlowSourceEvent)).one()
    attestation = session.scalars(select(CashFlowSourceAttestation)).one()
    decision = session.scalars(select(CashFlowReconciliationDecision)).one()
    universe = frozenset({account.account_id})
    assert resolve(session, event, attestation, decision, universe) is not None

    with session.no_autoflush:
        decision.decision_authority = "owner"
        assert resolve(session, event, attestation, decision, universe) is None
    session.rollback()


def _entry(transaction_id: str, classification: str) -> ExternalFlowEntry:
    return ExternalFlowEntry(
        flow_id=f"flow:{transaction_id}",
        date=ACATS_DAY,
        source_kind="investment_transaction",
        source_provider="plaid",
        signed_external_amount=Decimal(500),
        classification=classification,  # type: ignore[arg-type]
        classification_source="heuristic",
        classification_rule="test",
        currency="USD",
        account_ids=(1,),
        transaction_id=transaction_id,
    )


def test_ledger_fails_closed_when_it_disagrees_with_a_rule(session: Session):
    account = _account(session, "a")
    record = _row("rec-1", account, type_="transfer", subtype="transfer", amount="500")
    inflow = RuleResolution("e" * 64, "contribution_inflow", "external_in", "rec-1", ACATS_DAY)
    internal = RuleResolution("f" * 64, "zero_economics", "internal", "rec-1", ACATS_DAY)

    assert _rule_resolution_mismatches((inflow,), [_entry("rec-1", "external_in")], [record]) == []
    missing = _rule_resolution_mismatches((inflow,), [], [record])
    wrong = _rule_resolution_mismatches((inflow,), [_entry("rec-1", "external_out")], [record])
    leaked = _rule_resolution_mismatches((internal,), [_entry("rec-1", "external_in")], [record])

    for issues in (missing, wrong, leaked):
        assert [issue.code for issue in issues] == ["provenance_rule_resolution_mismatch"]


# --- Issues 2 and 4b: owner-ruled zero-value flow-through account -------------


def test_zero_value_ruling_verifies_identity_and_holdings(session: Session):
    feeder = _account(session, "feeder", institution="Fidelity")
    other = _account(session, "other", institution="Schwab")
    vti = _security(session, "VTI")
    session.commit()

    def ruling(account_id: int) -> ZeroValueFlowThroughRuling:
        return ZeroValueFlowThroughRuling(account_id, "Fidelity", date(2026, 11, 12))

    rulings = (ruling(feeder.account_id), ruling(other.account_id), ruling(9999))
    assert zero_value_ruling_contradictions(session, START, END, rulings) == {
        other.account_id: "institution_mismatch",
        9999: "account_missing",
    }
    assert zero_value_account_ids(session, START, END, rulings) == frozenset({feeder.account_id})

    _snapshot(session, feeder, vti, date(2026, 5, 20))
    session.commit()
    assert zero_value_ruling_contradictions(session, START, END, rulings[:1]) == {
        feeder.account_id: "holdings_reported"
    }
    assert zero_value_account_ids(session, START, END, rulings[:1]) == frozenset()
    # A window before the holdings still honors the ruling.
    assert zero_value_account_ids(session, START, date(2026, 5, 19), rulings[:1]) == frozenset(
        {feeder.account_id}
    )


def test_ruled_feeder_without_snapshots_does_not_block_daily_values(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    held = _account(session, "held")
    feeder = _account(session, "feeder", institution="Fidelity")
    vti = _security(session, "VTI")
    _snapshot(session, held, vti, label_carrying(START), "1000")
    _snapshot(session, held, vti, label_carrying(END), "1100")
    session.commit()

    blocked = performance_service._daily_portfolio_value_assessment(session, START, END)  # pyright: ignore[reportPrivateUsage]
    assert START not in blocked.values

    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (ZeroValueFlowThroughRuling(feeder.account_id, "Fidelity", date(2026, 11, 12)),),
    )
    ruled = performance_service._daily_portfolio_value_assessment(session, START, END)  # pyright: ignore[reportPrivateUsage]

    assert ruled.values[START] == Decimal(1000)
    assert ruled.values[END] == Decimal(1100)
    assert feeder.account_id in ruled.valuation_account_ids


def test_data_quality_reports_a_contradicted_ruling_but_not_a_missing_account(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    feeder = _account(session, "feeder", institution="Fidelity")
    vti = _security(session, "VTI")
    _snapshot(session, feeder, vti, date(2026, 5, 20))
    session.commit()
    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (
            ZeroValueFlowThroughRuling(feeder.account_id, "Fidelity", date(2026, 11, 12)),
            ZeroValueFlowThroughRuling(9999, "Fidelity", date(2026, 11, 12)),
        ),
    )

    findings = _find_contradicted_owner_rulings(session, END)

    assert [(f.category, f.context["account_id"], f.context["reason"]) for f in findings] == [
        (OWNER_RULING_CONTRADICTED, str(feeder.account_id), "holdings_reported")
    ]


# --- Issue 3: overlapping-broker warning -------------------------------------


def test_distinct_accounts_at_one_broker_are_not_double_counted(session: Session):
    plaid = _account(session, "p", institution="Robinhood", source="plaid", mask="1111")
    snap = _account(session, "s", institution="Robinhood", source="snaptrade", mask="2222")
    vti = _security(session, "VTI")
    qqq = _security(session, "QQQ")
    _snapshot(session, plaid, vti, END)
    _snapshot(session, snap, qqq, END)
    session.commit()

    assert _find_overlapping_broker_connections(session) == []


@pytest.mark.parametrize("basis", ["account_mask", "identical_positions"])
def test_same_account_through_two_aggregators_is_flagged(session: Session, basis: str):
    same_mask = basis == "account_mask"
    plaid = _account(session, "p", institution="Robinhood", source="plaid", mask="1111")
    snap = _account(
        session,
        "s",
        institution="Robinhood",
        source="snaptrade",
        mask="1111" if same_mask else None,
    )
    vti = _security(session, "VTI")
    _snapshot(session, plaid, vti, END)
    if not same_mask:
        _snapshot(session, snap, vti, END)
    session.commit()

    findings = _find_overlapping_broker_connections(session)

    assert [f.category for f in findings] == [OVERLAPPING_BROKER_CONNECTIONS]
    assert f"({basis})" in findings[0].context["matched_account_pairs"]


# --- Issue 5: Schwab RSU lapse & corroborated net share delivery --------------


def test_rsu_vest_lapse_and_delivery_resolve_with_sibling_corroboration(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    from portfolio_tracker.models import Price

    item = Item(
        source="snaptrade",
        plaid_item_id="item-schwab-rsu",
        institution_name="Schwab",
        is_data_active=True,
    )
    session.add(item)
    session.flush()
    awards = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-awards",
        name="Equity Awards",
        type="investment",
    )
    indiv = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-indiv",
        name="Individual",
        type="investment",
    )
    session.add_all([awards, indiv])
    session.flush()
    meta = _security(session, "META")
    _snapshot(session, indiv, meta, END, "1800")
    session.add(
        Price(
            security_id=meta.security_id,
            date=date(2026, 5, 18),
            close=Decimal("600"),
            source="yfinance",
            adjustment_basis="split_adjusted",
        )
    )
    _deliver(
        session,
        awards,
        "rsu-lapse-1",
        type_="lapse",
        subtype="lapse",
        on=date(2026, 5, 15),
        quantity="6",
        name="RESTRICTED STOCK LAPSE",
        security=meta,
    )
    _deliver(
        session,
        indiv,
        "rsu-delivery-1",
        type_="other",
        subtype="other",
        on=date(2026, 5, 18),
        quantity="3",
        name="META PLATFORMS INC CLASS A",
        security=meta,
    )
    session.commit()

    universe = frozenset({awards.account_id, indiv.account_id})

    # Without the owner zero-value ruling on Equity Awards, both fail closed.
    monkeypatch.setattr(owner_rulings, "ZERO_VALUE_FLOW_THROUGH", ())
    unruled = build_external_flow_ledger(session, START, END, account_ids=universe)
    assert len(unruled.issues) == 2

    # With the owner ruling on Equity Awards, both resolve deterministically.
    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (ZeroValueFlowThroughRuling(awards.account_id, "Schwab", date(2026, 12, 2)),),
    )
    ledger = build_external_flow_ledger(session, START, END, account_ids=universe)
    assert ledger.issues == ()
    assert sorted((r.rule, r.classification) for r in ledger.rule_resolutions) == [
        ("rsu_net_share_delivery", "external_in"),
        ("rsu_vest_lapse", "internal"),
    ]
    assert ledger.net_external_cashflow_in == Decimal("1800")
    assert [entry.subtype for entry in ledger.entries] == ["rsu_net_share_delivery"]
    coverage = assess_cashflow_source_coverage(session, START, END, account_ids=universe)
    assert coverage.is_complete

    from portfolio_tracker.services.external_flow_ledger import (
        effective_transaction_classifications,
    )

    txs = tuple(session.scalars(select(InvestmentTransaction)).all())
    tx_cls = effective_transaction_classifications(session, txs, account_ids=universe)
    assert tx_cls["rsu-lapse-1"] == "internal"
    assert tx_cls["rsu-delivery-1"] == "external_in"

    # Contradicting the zero-value ruling later in the same return window fails closed.
    _snapshot(session, awards, meta, END, "100")
    session.commit()
    contradicted = build_external_flow_ledger(session, START, END, account_ids=universe)
    assert len(contradicted.issues) == 2


def test_rsu_cumulative_deliveries_exceeding_lapse_fail_closed(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    from portfolio_tracker.models import Price

    item = Item(
        source="snaptrade",
        plaid_item_id="item-schwab-rsu-cum",
        institution_name="Schwab",
        is_data_active=True,
    )
    session.add(item)
    session.flush()
    awards = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-awards-cum",
        name="Equity Awards",
        type="investment",
    )
    indiv = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-indiv-cum",
        name="Individual",
        type="investment",
    )
    session.add_all([awards, indiv])
    session.flush()
    meta = _security(session, "META")
    for day in (date(2026, 5, 17), date(2026, 5, 18)):
        session.add(
            Price(
                security_id=meta.security_id,
                date=day,
                close=Decimal("600"),
                source="yfinance",
                adjustment_basis="split_adjusted",
            )
        )
    _deliver(
        session,
        awards,
        "rsu-lapse-6",
        type_="lapse",
        subtype="lapse",
        on=date(2026, 5, 15),
        quantity="6",
        name="RESTRICTED STOCK LAPSE",
        security=meta,
    )
    # Two 4-share deliveries individually <= 6, but 4 + 4 = 8 > 6: both must fail closed.
    sources = tuple(
        PlaidInvestmentTransaction(
            plaid_investment_transaction_id=tx_id,
            plaid_account_id=indiv.plaid_account_id,
            plaid_security_id=meta.plaid_security_id,
            date=day,
            name="META PLATFORMS INC CLASS A",
            quantity=Decimal("4"),
            amount=Decimal("0"),
            type="other",
            subtype="other",
            currency="USD",
        )
        for tx_id, day in (
            ("rsu-delivery-4a", date(2026, 5, 17)),
            ("rsu-delivery-4b", date(2026, 5, 18)),
        )
    )
    for src in sources:
        session.add(
            _row(
                src.plaid_investment_transaction_id,
                indiv,
                type_="other",
                subtype="other",
                on=src.date,
                quantity="4",
                amount="0",
                security=meta,
                name="META PLATFORMS INC CLASS A",
            )
        )
    session.flush()
    persist_provider_account_attestation(
        session,
        _capture(indiv, sources, {meta.plaid_security_id: meta.security_id}),
    )
    session.commit()

    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (ZeroValueFlowThroughRuling(awards.account_id, "Schwab", date(2026, 12, 2)),),
    )
    universe = frozenset({awards.account_id, indiv.account_id})
    ledger = build_external_flow_ledger(session, START, END, account_ids=universe)
    assert [issue.code for issue in ledger.issues] == [
        "provenance_current_decision_unresolved",
        "provenance_current_decision_unresolved",
    ]


def test_ruled_zero_value_account_does_not_block_observation_dates_or_weekly_values(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    from portfolio_tracker.services.weekly_values import build_daily_value_points

    held = _account(session, "held-obs")
    awards = _account(session, "awards-obs", institution="Schwab")
    vti = _security(session, "VTI")
    _snapshot(session, held, vti, label_carrying(START), "1000")
    _snapshot(session, held, vti, label_carrying(END), "1100")
    session.commit()

    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (ZeroValueFlowThroughRuling(awards.account_id, "Schwab", date(2026, 12, 2)),),
    )
    assert performance_service._complete_portfolio_observation_dates(session) == {START, END}  # pyright: ignore[reportPrivateUsage]
    assert performance_service._earliest_observed_date(session, START, END) == START  # pyright: ignore[reportPrivateUsage]
    expected, _points = build_daily_value_points(session, START, END)
    assert awards.account_id in expected


def test_rsu_delivery_without_sufficient_sibling_lapse_fails_closed(
    session: Session, monkeypatch: pytest.MonkeyPatch
):
    from portfolio_tracker.models import Price

    item = Item(
        source="snaptrade",
        plaid_item_id="item-schwab-rsu-bad",
        institution_name="Schwab",
        is_data_active=True,
    )
    session.add(item)
    session.flush()
    awards = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-awards-bad",
        name="Equity Awards",
        type="investment",
    )
    indiv = Account(
        item_id=item.item_id,
        plaid_account_id="schwab-indiv-bad",
        name="Individual",
        type="investment",
    )
    session.add_all([awards, indiv])
    session.flush()
    meta = _security(session, "META")
    session.add(
        Price(
            security_id=meta.security_id,
            date=date(2026, 5, 18),
            close=Decimal("600"),
            source="yfinance",
            adjustment_basis="split_adjusted",
        )
    )
    _deliver(
        session,
        awards,
        "rsu-lapse-small",
        type_="lapse",
        subtype="lapse",
        on=date(2026, 5, 15),
        quantity="2",
        name="RESTRICTED STOCK LAPSE",
        security=meta,
    )
    _deliver(
        session,
        indiv,
        "rsu-delivery-excess",
        type_="other",
        subtype="other",
        on=date(2026, 5, 18),
        quantity="3",
        name="META PLATFORMS INC CLASS A",
        security=meta,
    )
    session.commit()

    monkeypatch.setattr(
        owner_rulings,
        "ZERO_VALUE_FLOW_THROUGH",
        (ZeroValueFlowThroughRuling(awards.account_id, "Schwab", date(2026, 12, 2)),),
    )
    universe = frozenset({awards.account_id, indiv.account_id})
    ledger = build_external_flow_ledger(session, START, END, account_ids=universe)
    assert [issue.code for issue in ledger.issues] == ["provenance_current_decision_unresolved"]


def _record_valuation(
    session,
    account: Account,
    as_of: date,
    total_value: str,
    *,
    source_kind: str = "brokerage_statement",
    is_empty: bool = False,
) -> None:
    from portfolio_tracker.models import AccountValuationSourceKind

    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=account.account_id,
            as_of_date=as_of,
            as_of_at=None,
            total_value=Decimal(total_value),
            cash_value=None,
            currency="USD",
            source_kind=AccountValuationSourceKind(source_kind),
            source_provider="fidelity",
            source_reference=f"stmt-{account.account_id}-{as_of.isoformat()}",
            source_record_id=f"rec-{account.account_id}-{as_of.isoformat()}",
            source_payload_sha256="a" * 64,
            fetched_at=CAPTURED,
            is_complete=True,
            is_empty=is_empty,
        ),
    )


def test_effective_from_zero_value_ruling_requires_pre_sweep_and_exempts_post_sweep(
    session, monkeypatch
):
    """Acct 19 held $20,319.06 on 2025-11-30 before sweeping to $0 on 2025-12-24."""
    core = _account(session, "blink", institution="Fidelity", source="snaptrade")
    feeder = _account(session, "401k", institution="Fidelity", source="snaptrade")
    nov30 = date(2025, 11, 30)
    dec24 = date(2025, 12, 24)
    may31 = date(2026, 5, 31)

    _record_valuation(session, core, nov30, "100000.00")
    _record_valuation(session, feeder, nov30, "20319.06")
    _record_valuation(session, core, may31, "130000.00")
    session.commit()

    ruling = ZeroValueFlowThroughRuling(
        feeder.account_id, "Fidelity", date(2026, 11, 12), effective_from=dec24
    )
    monkeypatch.setattr(owner_rulings, "ZERO_VALUE_FLOW_THROUGH", (ruling,))
    monkeypatch.setattr(owner_rulings, "ACCOUNT_INCEPTION_RULINGS", ())

    # No contradiction on date.min..may31 because the nonzero balance predates effective_from.
    assert zero_value_ruling_contradictions(session, date.min, may31, (ruling,)) == {}
    assert _find_contradicted_owner_rulings(session, may31) == []
    # Whole-window helper excludes feeder only when start >= effective_from.
    assert zero_value_account_ids(session, nov30, may31, (ruling,)) == frozenset()
    assert zero_value_account_ids(session, dec24, may31, (ruling,)) == frozenset(
        {feeder.account_id}
    )

    # Per-date valuations require feeder on 2025-11-30 and exempt it on 2026-05-31.
    universe = frozenset({core.account_id, feeder.account_id})
    complete = _complete_account_valuations_by_date(session, nov30, may31, account_ids=universe)
    assert set(complete) == {nov30, may31}
    assert sum((row.total_value for row in complete[nov30]), Decimal(0)) == Decimal("120319.06")
    assert sum((row.total_value for row in complete[may31]), Decimal(0)) == Decimal("130000.00")

    # A nonzero valuation on/after effective_from contradicts the ruling and fails closed.
    _record_valuation(session, feeder, may31, "500.00")
    session.commit()
    assert zero_value_ruling_contradictions(session, date.min, may31, (ruling,)) == {
        feeder.account_id: "nonzero_valuation_reported"
    }
    findings = _find_contradicted_owner_rulings(session, may31)
    assert any(f.category == OWNER_RULING_CONTRADICTED for f in findings)


def test_inception_ruling_exempts_pre_open_dates_and_contradicts_prior_activity(
    session, monkeypatch
):
    """Unopened accounts hold $0 strictly before opened_on and fail closed on prior evidence."""
    existing = _account(session, "rh", institution="Robinhood", source="snaptrade")
    newer = _account(session, "sofi", institution="SoFi", source="plaid")
    jul24 = date(2024, 7, 31)
    open_day = date(2025, 5, 19)
    nov25 = date(2025, 11, 30)

    _record_valuation(session, existing, jul24, "100000.00")
    _record_valuation(session, existing, nov25, "110000.00")
    session.commit()

    inc = AccountInceptionRuling(newer.account_id, "SoFi", open_day, date(2026, 12, 2))
    monkeypatch.setattr(owner_rulings, "ZERO_VALUE_FLOW_THROUGH", ())
    monkeypatch.setattr(owner_rulings, "ACCOUNT_INCEPTION_RULINGS", (inc,))

    assert inception_ruling_contradictions(session, (inc,)) == {}
    rules = build_zero_value_date_rules(
        session, nov25, flow_through_rulings=(), inception_rulings=(inc,)
    )
    universe = frozenset({existing.account_id, newer.account_id})
    assert rules.required_on(universe, jul24) == frozenset({existing.account_id})
    assert rules.required_on(universe, open_day) == universe

    # jul24 is complete (newer not yet open); nov25 is incomplete until newer reports.
    complete = _complete_account_valuations_by_date(session, jul24, nov25, account_ids=universe)
    assert set(complete) == {jul24}
    assert sum((row.total_value for row in complete[jul24]), Decimal(0)) == Decimal("100000.00")

    # Once newer reports on nov25, both boundaries are complete.
    _record_valuation(session, newer, nov25, "50000.00")
    session.commit()
    complete2 = _complete_account_valuations_by_date(session, jul24, nov25, account_ids=universe)
    assert set(complete2) == {jul24, nov25}
    assert sum((row.total_value for row in complete2[nov25]), Decimal(0)) == Decimal("160000.00")

    # A transaction strictly before opened_on contradicts the inception ruling and fails closed.
    session.add(
        InvestmentTransaction(
            plaid_investment_transaction_id="pre-open-tx",
            account_id=newer.account_id,
            date=date(2025, 5, 18),
            name="Early buy",
            quantity=Decimal(1),
            amount=Decimal(100),
            type="buy",
            subtype="buy",
            currency="USD",
        )
    )
    session.commit()
    assert inception_ruling_contradictions(session, (inc,)) == {
        newer.account_id: "transaction_before_inception"
    }
    findings = _find_contradicted_owner_rulings(session, nov25)
    assert any(
        f.category == OWNER_RULING_CONTRADICTED
        and f.context["reason"] == "transaction_before_inception"
        for f in findings
    )
    complete3 = _complete_account_valuations_by_date(session, jul24, nov25, account_ids=universe)
    assert jul24 not in complete3


def test_nonzero_quantity_null_value_holding_contradicts_zero_value_ruling(session):
    """A holding with quantity != 0 and null institution_value must still contradict zero-value."""
    feeder = _account(session, "awards", institution="Schwab", source="snaptrade")
    sec = _security(session, "META")
    session.add(
        HoldingSnapshot(
            snapshot_date=date(2026, 5, 15),
            account_id=feeder.account_id,
            security_id=sec.security_id,
            quantity=Decimal(5),
            institution_value=None,
            institution_price=None,
        )
    )
    session.commit()
    ruling = ZeroValueFlowThroughRuling(feeder.account_id, "Schwab", date(2026, 12, 2))
    assert zero_value_ruling_contradictions(session, START, END, (ruling,)) == {
        feeder.account_id: "holdings_reported"
    }
    series = compute_performance_series(session, START, END)
    assert series.calculation_status == "unavailable"


def test_all_exempt_snapshot_date_is_never_marked_complete(session, monkeypatch):
    """A zero-quantity snapshot on a date where every account is exempt must not return $0 complete."""
    from portfolio_tracker.services.performance import (
        _complete_snapshot_dates,  # pyright: ignore[reportPrivateUsage]
    )

    feeder = _account(session, "awards-empty", institution="Schwab", source="snaptrade")
    sec = _security(session, "META")
    session.add(
        HoldingSnapshot(
            snapshot_date=START,
            account_id=feeder.account_id,
            security_id=sec.security_id,
            quantity=Decimal(0),
            institution_value=Decimal(0),
            institution_price=Decimal(100),
        )
    )
    session.commit()
    ruling = ZeroValueFlowThroughRuling(feeder.account_id, "Schwab", date(2026, 12, 2))
    monkeypatch.setattr(owner_rulings, "ZERO_VALUE_FLOW_THROUGH", (ruling,))
    monkeypatch.setattr(owner_rulings, "ACCOUNT_INCEPTION_RULINGS", ())

    assert (
        _complete_snapshot_dates(session, {START}, account_ids=frozenset({feeder.account_id}))
        == frozenset()
    )
    # Inverted date range must fail closed (return empty, never bypass checks).
    assert zero_value_account_ids(session, END, START, (ruling,)) == frozenset()


def test_tampered_valuation_on_exempt_account_rejects_date(session, monkeypatch):
    """A corrupted receipt on an exempt account must fail closed instead of being ignored."""
    from portfolio_tracker.models import AccountValuationObservation

    core = _account(session, "core-t", institution="Fidelity", source="snaptrade")
    feeder = _account(session, "feeder-t", institution="Schwab", source="snaptrade")
    _record_valuation(session, core, START, "50000.00")
    _record_valuation(session, feeder, START, "0.00", is_empty=True)
    session.flush()
    tampered = (
        session.query(AccountValuationObservation).filter_by(account_id=feeder.account_id).one()
    )
    tampered.observation_key = "0" * 64
    session.commit()

    ruling = ZeroValueFlowThroughRuling(feeder.account_id, "Schwab", date(2026, 12, 2))
    monkeypatch.setattr(owner_rulings, "ZERO_VALUE_FLOW_THROUGH", (ruling,))
    monkeypatch.setattr(owner_rulings, "ACCOUNT_INCEPTION_RULINGS", ())

    universe = frozenset({core.account_id, feeder.account_id})
    assert _complete_account_valuations_by_date(session, START, START, account_ids=universe) == {}


# --- Issue 6: Plaid withdraws rows it delivered earlier ----------------------


def test_withdrawn_rows_warn_per_account_until_each_row_is_gone(session: Session):
    first, second = _account(session, "a"), _account(session, "b")
    withdrawn = {
        record_id: _row(record_id, account, type_="buy", subtype="buy", amount="10")
        for record_id, account in (("w1", first), ("w2", first), ("w3", second))
    }
    session.add_all(withdrawn.values())
    session.flush()
    record_withdrawn_record_ids(session, first.item_id, {first.account_id: ["w1", "w2"]})
    record_withdrawn_record_ids(session, second.item_id, {second.account_id: ["w3"]})

    findings = _find_withdrawn_provider_rows(session)

    assert [(f.category, f.context["account_id"], f.context["record_ids"]) for f in findings] == [
        (PROVIDER_WITHDRAWN_TRANSACTIONS, str(first.account_id), "w1,w2"),
        (PROVIDER_WITHDRAWN_TRANSACTIONS, str(second.account_id), "w3"),
    ]
    key = finding_key(findings[0])
    assert "w1" not in key and "w2" not in key

    # The owner deletes one row and excludes another, where that table exists.
    session.delete(withdrawn["w1"])
    session.execute(
        text(
            "CREATE TABLE transaction_exclusions "
            "(plaid_investment_transaction_id TEXT PRIMARY KEY, reason TEXT NOT NULL)"
        )
    )
    session.execute(text("INSERT INTO transaction_exclusions VALUES ('w3', 'duplicate')"))
    session.flush()

    (finding,) = _find_withdrawn_provider_rows(session)

    assert (finding.context["account_id"], finding.context["record_ids"]) == (
        str(first.account_id),
        "w2",
    )
    assert finding_key(finding) != key


# --- Issue 7: shares move with no trade on record -----------------------------

SHARE_TODAY = date(2026, 6, 30)


def _shares(
    session: Session,
    account: Account,
    security: Security,
    quantities: dict[date, str],
    unit_price: str = "50",
) -> None:
    session.add_all(
        holding(
            account,
            security,
            day,
            quantity,
            institution_value=Decimal(quantity) * Decimal(unit_price),
        )
        for day, quantity in quantities.items()
    )


def _reporting(session: Session, account: Account, *days: date) -> None:
    """A steady position, so the account reports on each day."""
    vti = session.scalar(select(Security).where(Security.ticker == "VTI"))
    _shares(session, account, vti or _security(session, "VTI"), dict.fromkeys(days, "10"))


def _may(*days: int) -> list[date]:
    return [date(2026, 5, day) for day in days]


def _share_findings(session: Session) -> list[tuple[str, str, str, str]]:
    session.flush()
    return [
        (f.context["account_id"], f.context["ticker"], f.context["date"], f.context["shares"])
        for f in _find_unexplained_share_changes(session, SHARE_TODAY)
    ]


def test_a_sale_with_no_trade_is_reported(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3, 4))
    _shares(session, account, _security(session, "XYZ"), dict(zip(_may(1, 2), ["100", "100"])))

    findings = _find_unexplained_share_changes(session, SHARE_TODAY)

    assert _share_findings(session) == [(str(account.account_id), "XYZ", "2026-05-03", "-100")]
    assert findings[0].category == UNEXPLAINED_SHARE_CHANGE
    # The key names account, date, and a hash of the ticker, never the share count.
    assert finding_key(findings[0]).startswith(
        f"{UNEXPLAINED_SHARE_CHANGE}|warning|account_id={account.account_id}|date=2026-05-03|ref="
    )


@pytest.mark.parametrize(
    "sold_on",
    [pytest.param(date(2026, 5, 2), id="next-snapshot"), pytest.param(date(2026, 5, 7), id="lag")],
)
def test_a_recorded_sale_explains_the_change(session: Session, sold_on: date):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3, 4, 5, 6, 7, 8))
    xyz = _security(session, "XYZ")
    _shares(session, account, xyz, dict(zip(_may(1, 2), ["100", "100"])))
    session.add(
        transaction("sale", account, sold_on, "sell", amount="-5000", security=xyz, quantity=-100)
    )

    assert _share_findings(session) == []


def test_a_change_inside_the_lag_window_is_not_judged_yet(session: Session):
    account = _account(session, "a")
    recent = [SHARE_TODAY - timedelta(days=days) for days in (5, 4, 3)]
    _reporting(session, account, *recent)
    _shares(session, account, _security(session, "XYZ"), {recent[0]: "100", recent[1]: "100"})

    assert _share_findings(session) == []


def test_a_day_without_rows_is_missing_data_and_the_first_snapshot_is_a_baseline(
    session: Session,
):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 13))
    _reporting(session, _account(session, "b"), *_may(*range(1, 14)))
    # This account has no rows from May 3 to 12; XYZ appears with its first snapshot.
    _shares(session, account, _security(session, "XYZ"), dict.fromkeys(_may(1, 2, 13), "5"))

    assert _share_findings(session) == []


def test_two_security_records_of_one_ticker_are_one_position(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3))
    plaid_record = _security(session, "XYZ")
    snaptrade_record = Security(plaid_security_id="snaptrade:XYZ", ticker="xyz", type="etf")
    session.add(snaptrade_record)
    session.flush()
    _shares(session, account, plaid_record, dict(zip(_may(1, 2), ["100", "100"])))
    _shares(session, account, snaptrade_record, {date(2026, 5, 3): "100"})

    assert _share_findings(session) == []


def test_cash_equivalents_and_small_changes_are_ignored(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3))
    sweep = Security(plaid_security_id="sweep", ticker="SPAXX", is_cash_equivalent=True)
    session.add(sweep)
    session.flush()
    _shares(session, account, sweep, dict(zip(_may(1, 2, 3), ["100", "100", "9000"])), "1")
    # One share at $99.99 stays under the $100 floor.
    _shares(
        session,
        account,
        _security(session, "XYZ"),
        dict(zip(_may(1, 2, 3), ["10", "10", "9"])),
        "99.99",
    )

    assert Decimal(100) == UNEXPLAINED_SHARE_CHANGE_MIN_VALUE
    assert _share_findings(session) == []


@pytest.mark.parametrize(
    ("held", "traded"),
    [pytest.param("1", "100", id="contracts"), pytest.param("100", "1", id="shares")],
)
def test_option_units_may_differ_between_snapshot_and_trade(
    session: Session, held: str, traded: str
):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3))
    option = Security(plaid_security_id="option", ticker="XYZ260619C00050000", type="derivative")
    session.add(option)
    session.flush()
    _shares(session, account, option, {date(2026, 5, 3): held}, "300")
    session.add(
        transaction(
            "open", account, date(2026, 5, 2), "buy", amount="300", security=option, quantity=traded
        )
    )

    assert _share_findings(session) == []


def _option(session: Session) -> Security:
    option = Security(plaid_security_id="option", ticker="XYZ260619C00050000", type="derivative")
    session.add(option)
    session.flush()
    return option


def test_an_option_sign_flip_without_a_trade_is_not_a_share_change(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3, 4))
    _shares(session, account, _option(session), dict(zip(_may(1, 2, 3, 4), ["1", "1", "-1", "-1"])))

    assert _share_findings(session) == []


def test_an_option_short_sale_stored_as_long_matches_its_trade(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3, 4))
    option = _option(session)
    _shares(session, account, option, dict(zip(_may(3, 4), ["1", "-1"])), "300")
    session.add(
        transaction(
            "short", account, date(2026, 5, 2), "sell", amount="300", security=option, quantity="1"
        )
    )

    assert _share_findings(session) == []


def test_a_long_option_that_vanishes_without_a_trade_is_reported(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3))
    _shares(session, account, _option(session), dict(zip(_may(1, 2), ["1", "1"])), "300")

    assert _share_findings(session) == [
        (str(account.account_id), "XYZ260619C00050000", "2026-05-03", "-1")
    ]


def test_a_split_is_not_a_share_change(session: Session):
    account = _account(session, "a")
    _reporting(session, account, *_may(1, 2, 3))
    xyz = _security(session, "XYZ")
    _shares(session, account, xyz, dict(zip(_may(1, 2, 3), ["100", "100", "200"])))
    session.add(StockSplit(security_id=xyz.security_id, split_date=date(2026, 5, 3), ratio=2))

    assert _share_findings(session) == []
