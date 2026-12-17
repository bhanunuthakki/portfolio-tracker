"""Regression tests for Wave 4 source-marked time-series parity, warnings, and bulk overrides."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from portfolio_tracker.jobs import daily_values
from portfolio_tracker.models import (
    Account,
    AccountValuationSourceKind,
    InvestmentTransaction,
    Item,
    PortfolioValueDaily,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    Security,
    StockSplit,
    TransactionOverride,
)
from portfolio_tracker.services import performance as performance_service
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    canonical_account_balance_source_sha256,
    record_account_valuation_observation,
)
from portfolio_tracker.services.v1_common import W_CALCULATION_UNAVAILABLE


def test_daily_values_marks_complete_account_valuation_observation_as_snapshot(
    engine, session, monkeypatch
):
    item = Item(source="plaid", institution_name="Broker", is_data_active=True)
    session.add(item)
    session.flush()
    acct = Account(
        item_id=item.item_id, plaid_account_id="obs-a1", name="Brokerage", type="investment"
    )
    session.add(acct)
    session.flush()

    day = date(2025, 6, 2)
    ref = "investments/holdings/get.accounts[].balances.last_updated_datetime"
    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=acct.account_id,
            as_of_date=day,
            as_of_at=datetime(2025, 6, 2, 20, 0, tzinfo=UTC),
            total_value=Decimal("25000.00"),
            cash_value=Decimal("1000.00"),
            currency="USD",
            source_kind=AccountValuationSourceKind.PROVIDER_API,
            source_provider="plaid",
            source_reference=ref,
            source_record_id="obs-a1",
            source_payload_sha256=canonical_account_balance_source_sha256(
                source_provider="plaid",
                provider_account_id="obs-a1",
                source_reference=ref,
                as_of_date=day,
                total_value=Decimal("25000.00"),
                cash_value=Decimal("1000.00"),
                currency="USD",
            ),
            fetched_at=datetime(2025, 6, 2, 20, 5, tzinfo=UTC),
            is_complete=True,
            is_empty=False,
        ),
    )
    session.commit()

    monkeypatch.setattr(daily_values, "SessionLocal", lambda: Session(engine))
    written = daily_values.run(start_date=day, end_date=day)
    assert written == 1

    session.expire_all()
    row = session.get(PortfolioValueDaily, day)
    assert row is not None
    assert row.total_value == Decimal("25000.00")
    assert row.source == "snapshot"

    # Modeled rebuild must preserve observed rows derived from account valuations.
    preview = daily_values.preview_modeled_cache_rebuild(session, day, day)
    assert preview.observed_rows_preserved == 1
    assert preview.modeled_rows_to_replace == 0


def test_value_subset_with_prices_applies_split_factors_and_filters_nonpositive_prices(session):
    from factories import holding, label_carrying
    from portfolio_tracker.services.account_ledger import build_account_ledger

    item = Item(source="plaid", plaid_item_id="i-split", institution_name="B", is_data_active=True)
    session.add(item)
    session.flush()
    acct = Account(item_id=item.item_id, plaid_account_id="a-split", name="B", type="investment")
    sec = Security(plaid_security_id="sec-split", ticker="SPLT", type="etf")
    session.add_all([acct, sec])
    session.flush()

    # 2-for-1 split on 2025-05-10; split-adjusted price on 2025-05-05 is $50.
    # 10 pre-split shares on 2025-05-05 = 20 split-adjusted shares * $50 = $1,000.
    session.add(
        StockSplit(security_id=sec.security_id, split_date=date(2025, 5, 10), ratio=Decimal("2"))
    )
    session.add_all(
        [
            holding(acct, sec, label_carrying(date(2025, 5, 5)), 10, institution_value=1000),
            holding(acct, sec, label_carrying(date(2025, 5, 6)), 10, institution_value=1000),
            holding(acct, sec, label_carrying(date(2025, 5, 7)), 10, institution_value=1000),
            Price(
                security_id=sec.security_id,
                date=date(2025, 5, 5),
                close=Decimal("50.00"),
                source=PriceSource.YFINANCE.value,
                adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
            ),
            # Non-positive price on 2025-05-06 must be skipped in favor of 2025-05-05 ($50).
            Price(
                security_id=sec.security_id,
                date=date(2025, 5, 6),
                close=Decimal("0.00"),
                source=PriceSource.YFINANCE.value,
                adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
            ),
            # Ineligible Stooq price on 2025-05-07 must be skipped in favor of eligible 2025-05-05 ($50).
            Price(
                security_id=sec.security_id,
                date=date(2025, 5, 7),
                close=Decimal("999.00"),
                source=PriceSource.STOOQ.value,
                adjustment_basis=PriceAdjustmentBasis.UNKNOWN.value,
            ),
        ]
    )
    session.commit()

    ledger = build_account_ledger(
        session, date(2025, 5, 5), date(2025, 5, 7), account_ids=frozenset({acct.account_id})
    )
    assert ledger.portfolio_value(date(2025, 5, 5)) == Decimal("1000.00")
    assert ledger.portfolio_value(date(2025, 5, 6)) == Decimal("1000.00")
    assert ledger.portfolio_value(date(2025, 5, 7)) == Decimal("1000.00")


def test_v1_analytics_emit_calculation_unavailable_warning_when_unavailable(client):
    # On an empty DB, analytics endpoints report calculation_status='unavailable'
    # and must surface W_CALCULATION_UNAVAILABLE in meta.warnings.
    for path in (
        "/api/v1/analytics/position-performance?start_date=2025-01-01&end_date=2025-06-01",
        "/api/v1/analytics/risk?start_date=2025-01-01&end_date=2025-06-01",
        "/api/v1/analytics/beta?start_date=2025-01-01&end_date=2025-06-01",
        "/api/v1/analytics/drawdown?start_date=2025-01-01&end_date=2025-06-01",
        "/api/v1/analytics/attribution?start_date=2025-01-01&end_date=2025-06-01",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        payload = resp.json()
        warning_codes = [w["code"] for w in payload["meta"]["warnings"]]
        assert W_CALCULATION_UNAVAILABLE in warning_codes, (path, payload)


def test_bulk_transaction_overrides_endpoint_is_atomic_and_commits_once(client, session):
    item = Item(source="plaid", institution_name="Broker")
    session.add(item)
    session.flush()
    acct = Account(item_id=item.item_id, plaid_account_id="a1", name="Acct", type="investment")
    session.add(acct)
    session.flush()

    tx1 = InvestmentTransaction(
        plaid_investment_transaction_id="bulk-tx-1",
        account_id=acct.account_id,
        date=date(2025, 5, 1),
        name="Transfer 1",
        type="transfer",
        subtype="transfer",
        quantity=Decimal("0"),
        amount=Decimal("100.00"),
        currency="USD",
    )
    tx2 = InvestmentTransaction(
        plaid_investment_transaction_id="bulk-tx-2",
        account_id=acct.account_id,
        date=date(2025, 5, 2),
        name="Transfer 2",
        type="transfer",
        subtype="transfer",
        quantity=Decimal("0"),
        amount=Decimal("-100.00"),
        currency="USD",
    )
    session.add_all([tx1, tx2])
    session.commit()

    # Invalid classification rejects atomically before any row is written.
    bad = client.put(
        "/api/overrides/transactions/bulk",
        json={
            "items": [
                {"plaid_investment_transaction_id": "bulk-tx-1", "classification": "internal"},
                {"plaid_investment_transaction_id": "bulk-tx-2", "classification": "bogus"},
            ]
        },
    )
    assert bad.status_code == 400
    assert session.query(TransactionOverride).count() == 0

    # Missing transaction ID rejects atomically before any row is written.
    missing = client.put(
        "/api/overrides/transactions/bulk",
        json={
            "items": [
                {"plaid_investment_transaction_id": "bulk-tx-1", "classification": "internal"},
                {"plaid_investment_transaction_id": "does-not-exist", "classification": "internal"},
            ]
        },
    )
    assert missing.status_code == 404
    assert session.query(TransactionOverride).count() == 0

    # Valid batch commits all rows cleanly in input order.
    ok = client.put(
        "/api/overrides/transactions/bulk",
        json={
            "items": [
                {
                    "plaid_investment_transaction_id": "bulk-tx-1",
                    "classification": "internal",
                    "notes": "ACATS pair",
                },
                {
                    "plaid_investment_transaction_id": "bulk-tx-2",
                    "classification": "external_in",
                    "notes": "Deposit",
                },
            ]
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert [row["plaid_investment_transaction_id"] for row in body] == ["bulk-tx-1", "bulk-tx-2"]
    assert [row["classification"] for row in body] == ["internal", "external_in"]
    assert session.query(TransactionOverride).count() == 2
