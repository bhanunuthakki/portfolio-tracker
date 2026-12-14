"""Regression and query-bound tests for Wave 2 read and analytics speedups."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import event

from portfolio_tracker.models import (
    Account,
    CashFlowReconciliationDecision,
    CashFlowSourceAttestation,
    CashFlowSourceEvent,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    Security,
    TransactionOverride,
)
from portfolio_tracker.services._price_series import SortedPriceSeries
from portfolio_tracker.services._session_cache import get_session_cache
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_decision_payload_sha256,
    canonical_source_event_set_sha256,
)
from portfolio_tracker.services.external_flow_ledger import (
    build_external_flow_ledger,
    effective_transaction_classifications_for_page,
)
from portfolio_tracker.services.owner_rulings import (
    build_zero_value_date_rules,
    inception_ruling_contradictions,
    zero_value_ruling_contradictions,
)
from portfolio_tracker.services.provider_decision_rules import resolve, resolve_events
from portfolio_tracker.services.v1_accounts import _account_snapshot_values


def _count_queries(session, fn):
    count = 0

    def _on_exec(*_args):
        nonlocal count
        count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", _on_exec)
    try:
        result = fn()
    finally:
        event.remove(bind, "before_cursor_execute", _on_exec)
    return result, count


def test_sorted_price_series_and_cursor_handle_staleness_and_nonpositive():
    series = SortedPriceSeries.from_mapping(
        {
            date(2025, 1, 2): Decimal("100.00"),
            date(2025, 1, 5): Decimal("0.00"),
            date(2025, 1, 10): Decimal("110.00"),
        }
    )
    cursor = series.cursor()
    assert cursor.fresh_positive_on_or_before(date(2025, 1, 1), 14) is None
    assert cursor.fresh_positive_on_or_before(date(2025, 1, 3), 14) == Decimal("100.00")
    # Skips non-positive 2025-01-05 back to 2025-01-02 within 14d
    assert cursor.fresh_positive_on_or_before(date(2025, 1, 6), 14) == Decimal("100.00")
    assert cursor.fresh_positive_on_or_before(date(2025, 1, 12), 14) == Decimal("110.00")
    # Stale after 14d
    assert cursor.fresh_positive_on_or_before(date(2025, 1, 30), 14) is None


def test_session_cache_clears_on_flush_commit_and_rollback(session):
    cache = get_session_cache(session)
    cache["probe"] = 42
    assert get_session_cache(session)["probe"] == 42

    session.add(Item(source="plaid", institution_name="Broker"))
    session.flush()
    assert "probe" not in get_session_cache(session)

    get_session_cache(session)["probe"] = 99
    session.commit()
    assert "probe" not in get_session_cache(session)

    get_session_cache(session)["probe"] = 100
    session.add(Item(source="plaid", institution_name="Rollback Broker"))
    session.rollback()
    assert "probe" not in get_session_cache(session)


def test_owner_rulings_uses_at_most_4_queries_and_caches_in_session(session):
    _, first_q = _count_queries(
        session,
        lambda: (
            zero_value_ruling_contradictions(session, date(2025, 1, 1), date(2025, 12, 31)),
            inception_ruling_contradictions(session),
            build_zero_value_date_rules(session, date(2025, 12, 31)),
        ),
    )
    assert first_q <= 4

    _, second_q = _count_queries(
        session,
        lambda: build_zero_value_date_rules(session, date(2025, 12, 31)),
    )
    assert second_q == 0


def test_account_snapshot_values_runs_single_grouped_query(session):
    item = Item(source="plaid", institution_name="Broker")
    session.add(item)
    session.flush()
    sec = Security(plaid_security_id="sec-1", ticker="AAPL", type="equity")
    session.add(sec)
    session.flush()
    for i in range(6):
        acct = Account(
            item_id=item.item_id,
            plaid_account_id=f"acct-{i}",
            name=f"Account {i}",
            type="investment",
        )
        session.add(acct)
        session.flush()
        session.add(
            HoldingSnapshot(
                snapshot_date=date(2025, 6, 1),
                account_id=acct.account_id,
                security_id=sec.security_id,
                quantity=Decimal("10"),
                institution_value=Decimal("1000"),
            )
        )
    session.commit()

    values, queries = _count_queries(session, lambda: _account_snapshot_values(session))
    assert len(values) == 6
    assert queries == 1


def test_batch_provider_decision_rules_matches_single_resolve_with_bounded_queries(session):
    item = Item(source="plaid", institution_name="Broker")
    session.add(item)
    session.flush()
    acct1 = Account(item_id=item.item_id, plaid_account_id="a1", name="Acct 1", type="investment")
    acct2 = Account(item_id=item.item_id, plaid_account_id="a2", name="Acct 2", type="investment")
    sec = Security(plaid_security_id="sec-acats", ticker="MSFT", type="equity")
    session.add_all([acct1, acct2, sec])
    session.flush()

    tx_contrib = InvestmentTransaction(
        plaid_investment_transaction_id="tx-contrib",
        account_id=acct1.account_id,
        date=date(2025, 5, 1),
        name="Contribution",
        type="transfer",
        subtype="transfer",
        quantity=Decimal("0"),
        amount=Decimal("500.00"),
        currency="USD",
    )
    tx_out = InvestmentTransaction(
        plaid_investment_transaction_id="tx-out",
        account_id=acct1.account_id,
        security_id=sec.security_id,
        date=date(2025, 5, 2),
        name="Outgoing transfer",
        type="cash",
        subtype="external_asset_transfer_out",
        quantity=Decimal("-10"),
        amount=Decimal("0"),
        currency="USD",
    )
    tx_in = InvestmentTransaction(
        plaid_investment_transaction_id="tx-in",
        account_id=acct2.account_id,
        security_id=sec.security_id,
        date=date(2025, 5, 3),
        name="Incoming transfer",
        type="cash",
        subtype="external_asset_transfer_in",
        quantity=Decimal("10"),
        amount=Decimal("0"),
        currency="USD",
    )
    session.add_all([tx_contrib, tx_out, tx_in])
    session.flush()

    att = CashFlowSourceAttestation(
        attestation_key="b" * 64,
        account_id=acct1.account_id,
        coverage_start=date(2025, 5, 1),
        coverage_end=date(2025, 5, 10),
        source_type="provider_api",
        source_reference="investments/transactions/get",
        source_sha256="b" * 64,
        captured_at=datetime(2025, 5, 11, tzinfo=UTC),
        approved_at=datetime(2025, 5, 11, tzinfo=UTC),
    )
    session.add(att)
    session.flush()

    ev_c = CashFlowSourceEvent(
        source_event_id="1" * 64,
        attestation_id=att.attestation_id,
        source_record_id="tx-contrib",
        source_locator_kind="provider_record",
        source_locator="tx-contrib",
        source_row_sha256="1" * 64,
        activity_date=date(2025, 5, 1),
        source_amount=Decimal("500.00"),
        source_amount_sign_basis="provider_reported",
        currency="USD",
    )
    ev_o = CashFlowSourceEvent(
        source_event_id="2" * 64,
        attestation_id=att.attestation_id,
        source_record_id="tx-out",
        source_locator_kind="provider_record",
        source_locator="tx-out",
        source_row_sha256="2" * 64,
        activity_date=date(2025, 5, 2),
        source_amount=Decimal("0"),
        source_amount_sign_basis="provider_reported",
        currency="USD",
    )
    session.add_all([ev_c, ev_o])
    session.flush()

    dec_c = CashFlowReconciliationDecision(
        decision_key="c" * 64,
        source_event_id=ev_c.source_event_id,
        resolution_kind="unresolved",
        decision_authority="provider",
        confidence="provisional",
        assumption_code="provider_transfer_classification_unresolved",
        methodology_version="provider-api-v1",
        decision_payload_sha256="c" * 64,
        approved_at=datetime(2025, 5, 11, tzinfo=UTC),
    )
    dec_o = CashFlowReconciliationDecision(
        decision_key="d" * 64,
        source_event_id=ev_o.source_event_id,
        resolution_kind="unresolved",
        decision_authority="provider",
        confidence="provisional",
        assumption_code="provider_in_kind_requires_reconciliation",
        methodology_version="provider-api-v1",
        decision_payload_sha256="d" * 64,
        approved_at=datetime(2025, 5, 11, tzinfo=UTC),
    )
    session.add_all([dec_c, dec_o])
    session.commit()

    universe = frozenset({acct1.account_id, acct2.account_id})
    for obj in (ev_c, att, dec_c, ev_o, dec_o):
        session.refresh(obj)
    triples = [(ev_c, att, dec_c), (ev_o, att, dec_o)]
    batch_res, batch_q = _count_queries(session, lambda: resolve_events(session, triples, universe))
    assert batch_q <= 3
    assert batch_res[ev_c.source_event_id] == resolve(session, ev_c, att, dec_c, universe)
    assert batch_res[ev_o.source_event_id] == resolve(session, ev_o, att, dec_o, universe)


def test_page_transaction_classifications_match_full_ledger(session):
    item = Item(source="plaid", institution_name="Broker")
    session.add(item)
    session.flush()
    acct = Account(item_id=item.item_id, plaid_account_id="acct-p", name="Acct", type="investment")
    session.add(acct)
    session.flush()

    tx1 = InvestmentTransaction(
        plaid_investment_transaction_id="tx-p1",
        account_id=acct.account_id,
        date=date(2025, 4, 1),
        name="Deposit",
        type="cash",
        subtype="deposit",
        quantity=Decimal("0"),
        amount=Decimal("-200.00"),
        currency="USD",
    )
    tx2 = InvestmentTransaction(
        plaid_investment_transaction_id="tx-p2",
        account_id=acct.account_id,
        date=date(2025, 4, 2),
        name="Manual override row",
        type="cash",
        subtype="transfer",
        quantity=Decimal("0"),
        amount=Decimal("-100.00"),
        currency="USD",
    )
    session.add_all([tx1, tx2])
    session.add(
        TransactionOverride(
            plaid_investment_transaction_id="tx-p2",
            classification="external_in",
        )
    )
    session.flush()

    att = CashFlowSourceAttestation(
        attestation_key="e" * 64,
        account_id=acct.account_id,
        coverage_start=date(2025, 4, 1),
        coverage_end=date(2025, 4, 30),
        source_type="provider_api",
        source_reference="ref",
        source_sha256="e" * 64,
        captured_at=datetime(2025, 5, 1, tzinfo=UTC),
        approved_at=datetime(2025, 5, 1, tzinfo=UTC),
        account_identity_sha256="e" * 64,
        account_mapping_basis="provider_account_id",
        account_mapping_confidence="exact",
        source_format="plaid_investment_transactions_api",
        parser_version="plaid_investment_tx.v3",
        source_timezone="provider-date",
        source_row_count=1,
        cashflow_candidate_count=1,
        source_event_set_sha256="e" * 64,
        manifest_sha256="e" * 64,
    )
    session.add(att)
    session.flush()
    ev = CashFlowSourceEvent(
        source_event_id="f" * 64,
        attestation_id=att.attestation_id,
        source_record_id="tx-p1",
        source_locator_kind="provider_record",
        source_locator="tx-p1",
        source_row_sha256="f" * 64,
        activity_date=date(2025, 4, 1),
        source_amount=Decimal("-200.00"),
        source_amount_sign_basis="provider_reported",
        currency="USD",
    )
    session.add(ev)
    session.flush()
    att.source_event_set_sha256 = canonical_source_event_set_sha256((ev,))
    dec = CashFlowReconciliationDecision(
        decision_key="9" * 64,
        source_event_id=ev.source_event_id,
        target_transaction_id="tx-p1",
        resolution_kind="provider_exact",
        classification="external_in",
        signed_external_amount=Decimal("200.00"),
        effective_date=date(2025, 4, 1),
        effective_date_basis="provider_posting",
        effective_timezone="provider-date",
        decision_authority="provider",
        confidence="exact",
        methodology_version="provider-api-v1",
        decision_payload_sha256="9" * 64,
        approved_at=datetime(2025, 5, 1, tzinfo=UTC),
    )
    dec.decision_payload_sha256 = canonical_decision_payload_sha256(dec)
    session.add(dec)
    session.commit()

    accts = frozenset({acct.account_id})
    page_cls = effective_transaction_classifications_for_page(
        session, (tx1, tx2), account_ids=accts
    )
    ledger = build_external_flow_ledger(session, date.min, date.max, account_ids=accts)
    ledger_cls = dict(ledger.provenance_transaction_classifications)
    assert page_cls["tx-p1"] == ledger_cls["tx-p1"]
    assert page_cls["tx-p2"] == "external_in"


def test_v1_benchmark_estimate_rejects_excessive_lookbacks_or_benchmarks(client):
    too_many_days = "&".join(f"lookback_days={d}" for d in range(10, 25))
    resp = client.get(f"/api/v1/analytics/benchmark-estimate?{too_many_days}")
    assert resp.status_code == 422

    too_many_benches = "&".join(f"benchmarks=B{i}" for i in range(25))
    resp2 = client.get(f"/api/v1/analytics/benchmark-estimate?{too_many_benches}")
    assert resp2.status_code == 422
