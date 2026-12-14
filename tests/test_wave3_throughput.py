"""Regression and query-bound tests for Wave 3 ingest, market-data, and provenance speedups."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from cryptography.fernet import Fernet
from sqlalchemy import event

from portfolio_tracker import config, crypto, plaid_client, snaptrade_client
from portfolio_tracker.api.routes import snaptrade as snaptrade_route
from portfolio_tracker.jobs import backfill, classify_securities, prices
from portfolio_tracker.models import (
    Account,
    CashFlowSourceAttestation,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    ItemSource,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    Security,
    SecurityClassification,
)
from portfolio_tracker.provider_delivery import (
    build_provider_delivery_metadata,
    canonical_normalized_record_set_sha256,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    persist_provider_account_attestation,
)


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


def test_cached_fernet_cipher_respects_key_rotation(monkeypatch):
    key1 = Fernet.generate_key().decode("utf-8")
    key2 = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("FERNET_KEY", key1)
    config.get_settings.cache_clear()
    try:
        ct1 = crypto.encrypt_token("secret-one")
        assert crypto.decrypt_token(ct1) == "secret-one"

        monkeypatch.setenv("FERNET_KEY", key2)
        config.get_settings.cache_clear()
        ct2 = crypto.encrypt_token("secret-two")
        assert crypto.decrypt_token(ct2) == "secret-two"
    finally:
        config.get_settings.cache_clear()


def test_single_pass_canonical_record_set_sha256_is_order_independent():
    rows = [
        {"b": 2, "a": "z", "label": "caf\u00e9"},
        {"a": "a", "b": 1, "label": "plain"},
    ]
    h1 = canonical_normalized_record_set_sha256(rows)
    h2 = canonical_normalized_record_set_sha256(list(reversed(rows)))
    assert h1 == h2
    assert len(h1) == 64


def test_persist_provider_account_attestation_uses_bounded_queries(session):
    item = Item(source=ItemSource.PLAID.value, institution_name="Broker")
    session.add(item)
    session.flush()
    acct = Account(
        item_id=item.item_id, plaid_account_id="pa-batch", name="Brokerage", type="investment"
    )
    session.add(acct)
    session.flush()

    start = date(2025, 1, 1)
    end = date(2025, 8, 1)
    txs: list[plaid_client.PlaidInvestmentTransaction] = []
    db_txs: list[InvestmentTransaction] = []
    for i in range(200):
        tx_date = start + timedelta(days=i % 200)
        tx_id = f"tx-batch-{i:04d}"
        tx = plaid_client.PlaidInvestmentTransaction(
            plaid_investment_transaction_id=tx_id,
            plaid_account_id="pa-batch",
            plaid_security_id=None,
            date=tx_date,
            name="Deposit",
            quantity=Decimal("0"),
            amount=Decimal("-100.00"),
            price=None,
            fees=None,
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        txs.append(tx)
        db_txs.append(
            InvestmentTransaction(
                plaid_investment_transaction_id=tx_id,
                account_id=acct.account_id,
                security_id=None,
                date=tx_date,
                name="Deposit",
                quantity=Decimal("0"),
                amount=Decimal("-100.00"),
                price=None,
                fees=None,
                type="cash",
                subtype="deposit",
                currency="USD",
            )
        )
    session.add_all(db_txs)
    session.commit()

    delivery = build_provider_delivery_metadata(
        provider="plaid",
        source_format="plaid_investment_transactions_api",
        parser_version="plaid_investment_tx.v3",
        requested_start_date=start,
        requested_end_date=end,
        page_count=1,
        provider_reported_total=len(txs),
        record_ids=[tx.plaid_investment_transaction_id for tx in txs],
        normalized_records=[tx.model_dump(mode="json") for tx in txs],
    )
    capture = ProviderAccountTransactionCapture(
        account_id=acct.account_id,
        provider_account_id="pa-batch",
        coverage_start=start,
        coverage_end=end,
        delivery=delivery,
        transactions=tuple(txs),
        security_ids_by_provider_id={},
        captured_at=datetime(2025, 8, 2, tzinfo=UTC),
    )

    result, queries = _count_queries(
        session, lambda: persist_provider_account_attestation(session, capture)
    )
    assert result.created is True
    assert result.cashflow_candidate_count == 200
    assert queries <= 25


def test_backfill_adaptive_window_uses_35d_when_all_accounts_have_recent_attestation(session):
    item = Item(source=ItemSource.PLAID.value, institution_name="Broker")
    session.add(item)
    session.flush()
    acct1 = Account(item_id=item.item_id, plaid_account_id="a1", name="A1", type="investment")
    acct2 = Account(item_id=item.item_id, plaid_account_id="a2", name="A2", type="investment")
    session.add_all([acct1, acct2])
    session.flush()

    end_date = date(2025, 9, 1)
    # Cold item: no attestations yet -> full 730-day window.
    assert backfill._adaptive_item_start_date(session, item.item_id, end_date) == (
        end_date - timedelta(days=backfill.PLAID_INVESTMENT_TX_RETENTION_DAYS)
    )

    # Only 1 of 2 accounts attested -> still full 730-day window.
    session.add(
        CashFlowSourceAttestation(
            attestation_key="1" * 64,
            account_id=acct1.account_id,
            coverage_start=date(2025, 1, 1),
            coverage_end=date(2025, 8, 31),
            source_type="provider_api",
            source_reference="ref",
            source_sha256="1" * 64,
            captured_at=datetime(2025, 9, 1, tzinfo=UTC),
            approved_at=datetime(2025, 9, 1, tzinfo=UTC),
        )
    )
    session.flush()
    assert backfill._adaptive_item_start_date(session, item.item_id, end_date) == (
        end_date - timedelta(days=backfill.PLAID_INVESTMENT_TX_RETENTION_DAYS)
    )

    # Both accounts attested through 2025-08-31 -> adaptive 35-day rolling window.
    session.add(
        CashFlowSourceAttestation(
            attestation_key="2" * 64,
            account_id=acct2.account_id,
            coverage_start=date(2025, 1, 1),
            coverage_end=date(2025, 8, 31),
            source_type="provider_api",
            source_reference="ref",
            source_sha256="2" * 64,
            captured_at=datetime(2025, 9, 1, tzinfo=UTC),
            approved_at=datetime(2025, 9, 1, tzinfo=UTC),
        )
    )
    session.flush()
    assert backfill._adaptive_item_start_date(session, item.item_id, end_date) == (
        end_date - timedelta(days=35)
    )


def test_snaptrade_upsert_item_avoids_redundant_secret_reencryption(session, monkeypatch):
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("FERNET_KEY", key)
    config.get_settings.cache_clear()
    try:
        fixture_value = Fernet.generate_key().decode("ascii")
        creds = snaptrade_client.SnapTradeUserCredentials(
            user_id="local-primary-snaptrade", user_secret=fixture_value
        )
        auth = snaptrade_client.SnapTradeBrokerageAuthorization(
            authorization_id="auth-1", brokerage_name="Fidelity"
        )
        item = snaptrade_route._upsert_item(
            session, snaptrade_route.SnapTradeProfile.PRIMARY, creds, auth
        )
        first_ct = item.snaptrade_user_secret_encrypted
        assert first_ct is not None

        item2 = snaptrade_route._upsert_item(
            session, snaptrade_route.SnapTradeProfile.PRIMARY, creds, auth
        )
        assert item2.snaptrade_user_secret_encrypted == first_ct
    finally:
        config.get_settings.cache_clear()


def test_prices_excludes_inactive_only_accounts_and_skips_stooq_for_occ_options(
    session, monkeypatch
):
    active_item = Item(source="plaid", institution_name="Active", is_data_active=True)
    inactive_item = Item(source="plaid", institution_name="Inactive", is_data_active=False)
    session.add_all([active_item, inactive_item])
    session.flush()

    active_acct = Account(
        item_id=active_item.item_id, plaid_account_id="aa", name="A", type="investment"
    )
    inactive_acct = Account(
        item_id=inactive_item.item_id, plaid_account_id="ia", name="I", type="investment"
    )
    sec_active = Security(plaid_security_id="sa", ticker="AAPL", type="equity")
    sec_inactive = Security(plaid_security_id="si", ticker="DEAD", type="equity")
    session.add_all([active_acct, inactive_acct, sec_active, sec_inactive])
    session.flush()

    session.add_all(
        [
            HoldingSnapshot(
                snapshot_date=date(2025, 5, 1),
                account_id=active_acct.account_id,
                security_id=sec_active.security_id,
                quantity=Decimal("10"),
            ),
            HoldingSnapshot(
                snapshot_date=date(2025, 5, 1),
                account_id=inactive_acct.account_id,
                security_id=sec_inactive.security_id,
                quantity=Decimal("5"),
            ),
        ]
    )
    session.commit()

    targets = prices._securities_to_price(session, date(2025, 5, 1), date(2025, 5, 10))
    assert [ticker for _, ticker in targets] == ["AAPL"]

    stooq_called: list[str] = []
    monkeypatch.setattr(prices, "_yfinance_history", lambda *args: {})
    monkeypatch.setattr(
        prices,
        "_stooq_history",
        lambda ticker, *args: stooq_called.append(ticker) or {},
    )
    _, source, _ = prices._fetch_history("NVDA260116C00150000", date(2025, 5, 1), date(2025, 5, 5))
    assert source == "none"
    assert stooq_called == []

    # Bulk _write_history preserves existing eligible yfinance prices against Stooq downgrades.
    session.add(
        Price(
            security_id=sec_active.security_id,
            date=date(2025, 5, 2),
            close=Decimal("200.00"),
            source=PriceSource.YFINANCE.value,
            adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
        )
    )
    session.commit()
    written, write_q = _count_queries(
        session,
        lambda: prices._write_history(
            session,
            sec_active,
            {date(2025, 5, 2): Decimal("199.00"), date(2025, 5, 3): Decimal("201.00")},
            source=PriceSource.STOOQ.value,
            adjustment_basis=PriceAdjustmentBasis.UNKNOWN.value,
        ),
    )
    assert written == 1
    assert write_q <= 2
    session.flush()
    assert session.get(Price, (sec_active.security_id, date(2025, 5, 2))).source == "yfinance"


def test_classify_securities_stops_retrying_unresolved_auto_region_after_first_only_missing_run(
    session,
):
    etf = Security(plaid_security_id="s-exotic", ticker="EXOT", type="et", is_cash_equivalent=False)
    session.add(etf)
    session.flush()
    session.add(
        SecurityClassification(
            security_id=etf.security_id, sector="ETF/Fund", region=None, source="auto"
        )
    )
    session.commit()

    calls: list[str] = []

    def fetch(ticker: str) -> dict[str, object]:
        calls.append(ticker)
        return {"category": "Unrecognized Exotic Category"}

    # First only_missing run retries once and stamps notes="auto:region_unavailable".
    classify_securities.classify_securities(session, fetch_info=fetch, only_missing=True)
    session.commit()
    assert calls == ["EXOT"]
    row = session.get(SecurityClassification, etf.security_id)
    assert row is not None and row.notes == "auto:region_unavailable"

    # Second only_missing run skips the permanently unresolved ticker.
    classify_securities.classify_securities(session, fetch_info=fetch, only_missing=True)
    session.commit()
    assert calls == ["EXOT"]

    # Explicit full refresh (only_missing=False) still retries and clears the sentinel when resolved.
    classify_securities.classify_securities(
        session,
        fetch_info=lambda t: {"category": "Foreign Large Blend"},
        only_missing=False,
    )
    session.commit()
    row = session.get(SecurityClassification, etf.security_id)
    assert row is not None and row.region == "International" and row.notes is None
