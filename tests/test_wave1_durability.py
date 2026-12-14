"""Regression tests for Wave 1 account-link durability, provenance guards, and backups."""

from __future__ import annotations

import os
import stat
from datetime import UTC, date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from portfolio_tracker import plaid_client, snaptrade_client
from portfolio_tracker.api.routes import snaptrade as snaptrade_routes
from portfolio_tracker.crypto import encrypt_token
from portfolio_tracker.jobs import backup, benchmarks, prices, snapshot
from portfolio_tracker.jobs._helpers import upsert_account, upsert_security
from portfolio_tracker.models import (
    Account,
    AccountValuationSourceKind,
    Benchmark,
    CashFlowSourceAttestation,
    HoldingSnapshot,
    Item,
    ItemSource,
    PolicyState,
    PolicyWeight,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    Security,
)
from portfolio_tracker.plaid_client import (
    HoldingsResponse,
    PlaidAccount,
    PlaidHolding,
    PlaidSecurity,
)
from portfolio_tracker.provider_delivery import ProviderDeliveryError
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    latest_complete_account_valuation_on_or_before,
    record_account_valuation_observation,
)


def test_snaptrade_register_user_scrubs_secrets_and_never_auto_wipes(session, monkeypatch):
    class _FakeAuth:
        def register_snap_trade_user(self, **_kwargs):
            raise RuntimeError(
                "400 Bad Request: user_id already exists "
                "https://api.snaptrade.com/x?userSecret=SUPER_SECRET_VALUE"
            )

    monkeypatch.setattr(
        snaptrade_client, "get_client", lambda: SimpleNamespace(authentication=_FakeAuth())
    )
    recover_called = False

    def _forbid_recover(_user_id: str):
        nonlocal recover_called
        recover_called = True
        raise AssertionError("recover_user must never be called automatically")

    monkeypatch.setattr(snaptrade_client, "recover_user", _forbid_recover)

    with pytest.raises(snaptrade_client.SnapTradeUserAlreadyExistsError) as raw_exc:
        snaptrade_client.register_user("local-primary-snaptrade")
    assert "SUPER_SECRET_VALUE" not in str(raw_exc.value)
    assert raw_exc.value.__cause__ is None

    with pytest.raises(HTTPException) as route_exc:
        snaptrade_routes._ensure_user_registered(  # pyright: ignore[reportPrivateUsage]
            session, snaptrade_routes.SnapTradeProfile.PRIMARY
        )
    assert route_exc.value.status_code == 409
    assert not recover_called


def test_snaptrade_delete_user_scrubs_exception_context(monkeypatch):
    class _FakeAuth:
        def delete_snap_trade_user(self, **_kwargs):
            raise RuntimeError("boom?userSecret=TOP_SECRET_123")

    monkeypatch.setattr(
        snaptrade_client, "get_client", lambda: SimpleNamespace(authentication=_FakeAuth())
    )
    with pytest.raises(ProviderDeliveryError) as exc_info:
        snaptrade_client.delete_user("local-primary-snaptrade")
    assert "TOP_SECRET_123" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_plaid_exchange_commits_item_before_holdings_error_and_supports_update_mode(
    client, session, monkeypatch
):
    monkeypatch.setattr(
        plaid_client, "exchange_public_token", lambda _tok: ("access-token-1", "plaid-item-1")
    )
    monkeypatch.setattr(
        plaid_client,
        "get_holdings",
        lambda _tok: (_ for _ in ()).throw(ProviderDeliveryError("PRODUCT_NOT_READY")),
    )

    resp = client.post(
        "/api/plaid/exchange-token",
        json={
            "public_token": "public-sandbox-1",
            "institution_id": "ins_1",
            "institution_name": "Test Broker",
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["accounts_linked"] == 0
    item_id = payload["item_id"]

    session.expire_all()
    stored_item = session.get(Item, item_id)
    assert stored_item is not None
    assert stored_item.plaid_access_token_encrypted is not None

    captured: dict[str, object] = {}

    def _fake_link_token(client_user_id: str, *, access_token: str | None = None) -> str:
        captured["client_user_id"] = client_user_id
        captured["access_token"] = access_token
        return "link-update-token"

    monkeypatch.setattr(plaid_client, "create_link_token", _fake_link_token)
    upd = client.post(f"/api/plaid/link-token?item_id={item_id}")
    assert upd.status_code == 200
    assert upd.json() == {"link_token": "link-update-token"}
    assert captured["access_token"] == "access-token-1"


def test_plaid_unlink_returns_409_when_attestations_exist(client, session):
    item = Item(
        source=ItemSource.PLAID.value,
        plaid_item_id="itm-protected",
        plaid_access_token_encrypted=encrypt_token("tok"),
        institution_name="Broker",
    )
    session.add(item)
    session.flush()
    acct = Account(
        item_id=item.item_id,
        plaid_account_id="acct-protected",
        name="Taxable",
        type="investment",
    )
    session.add(acct)
    session.flush()
    session.add(
        CashFlowSourceAttestation(
            attestation_key="a" * 64,
            account_id=acct.account_id,
            coverage_start=date(2025, 1, 1),
            coverage_end=date(2025, 1, 31),
            source_type="provider_api",
            source_reference="investments/transactions/get",
            source_sha256="a" * 64,
            captured_at=datetime(2025, 2, 1, tzinfo=UTC),
            approved_at=datetime(2025, 2, 1, tzinfo=UTC),
        )
    )
    session.commit()

    resp = client.delete(f"/api/plaid/items/{item.item_id}")
    assert resp.status_code == 409
    assert "data-active" in resp.json()["detail"]


def test_upsert_security_is_stable_across_plaid_snaptrade_and_duplicates(session):
    plaid_sec = Security(plaid_security_id="plaid-sec-aapl", ticker="AAPL", type="equity")
    dup_sec = Security(plaid_security_id="dup-sec-aapl", ticker="AAPL", type="equity")
    session.add_all([plaid_sec, dup_sec])
    session.flush()

    matched = upsert_security(
        session,
        PlaidSecurity(plaid_security_id="snaptrade:uuid-aapl", ticker="AAPL", type="cs"),
    )
    assert matched.security_id == plaid_sec.security_id
    # Must NOT overwrite native Plaid security_id with snaptrade:*
    assert matched.plaid_security_id == "plaid-sec-aapl"

    # Re-linking an account to a new Item updates item_id cleanly.
    item1 = Item(source="plaid", plaid_item_id="i1")
    item2 = Item(source="plaid", plaid_item_id="i2")
    session.add_all([item1, item2])
    session.flush()
    acct = upsert_account(
        session, item1.item_id, PlaidAccount(plaid_account_id="a1", name="Acct", type="investment")
    )
    relinked = upsert_account(
        session, item2.item_id, PlaidAccount(plaid_account_id="a1", name="Acct", type="investment")
    )
    assert relinked.account_id == acct.account_id
    assert relinked.item_id == item2.item_id


def test_prices_write_history_never_downgrades_eligible_yfinance_row(session):
    sec = Security(plaid_security_id="sec-nvda", ticker="NVDA", type="equity")
    session.add(sec)
    session.flush()
    d = date(2025, 6, 2)
    session.add(
        Price(
            security_id=sec.security_id,
            date=d,
            close=Decimal("135.50"),
            source=PriceSource.YFINANCE.value,
            adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
        )
    )
    session.flush()

    prices._write_history(  # pyright: ignore[reportPrivateUsage]
        session,
        sec,
        {d: Decimal("134.00"), date(2025, 6, 3): Decimal("136.00")},
        source=PriceSource.STOOQ.value,
        adjustment_basis=PriceAdjustmentBasis.UNKNOWN.value,
    )
    session.flush()

    existing = session.get(Price, (sec.security_id, d))
    assert existing is not None
    assert existing.close == Decimal("135.50")
    assert existing.source == PriceSource.YFINANCE.value
    assert existing.adjustment_basis == PriceAdjustmentBasis.SPLIT_ADJUSTED.value
    added = session.get(Price, (sec.security_id, date(2025, 6, 3)))
    assert added is not None
    assert added.source == PriceSource.STOOQ.value


def test_snapshot_preserves_manual_holding_origin(session, monkeypatch):
    item = Item(
        source="plaid",
        plaid_item_id="itm-snap",
        plaid_access_token_encrypted=encrypt_token("tok-snap"),
    )
    session.add(item)
    session.flush()
    acct = Account(
        item_id=item.item_id, plaid_account_id="acct-snap", name="Brokerage", type="investment"
    )
    manual_sec = Security(plaid_security_id="sec-manual", ticker="MAN", type="equity")
    session.add_all([acct, manual_sec])
    session.flush()
    snap_date = date(2025, 7, 1)
    session.add(
        HoldingSnapshot(
            snapshot_date=snap_date,
            account_id=acct.account_id,
            security_id=manual_sec.security_id,
            quantity=Decimal("10"),
            institution_value=Decimal("1000"),
            origin="manual",
        )
    )
    session.flush()

    monkeypatch.setattr(
        plaid_client,
        "get_holdings",
        lambda _tok: HoldingsResponse(
            accounts=[
                PlaidAccount(plaid_account_id="acct-snap", name="Brokerage", type="investment")
            ],
            securities=[PlaidSecurity(plaid_security_id="sec-live", ticker="LIVE", type="equity")],
            holdings=[
                PlaidHolding(
                    plaid_account_id="acct-snap",
                    plaid_security_id="sec-live",
                    quantity=Decimal("5"),
                    institution_price=Decimal("20"),
                    institution_value=Decimal("100"),
                )
            ],
            item_id="itm-snap",
        ),
    )

    snapshot._snapshot_item(session, item, snap_date)  # pyright: ignore[reportPrivateUsage]
    session.flush()

    manual_row = session.get(HoldingSnapshot, (snap_date, acct.account_id, manual_sec.security_id))
    assert manual_row is not None
    assert manual_row.origin == "manual"


def test_account_valuation_newer_incomplete_supersedes_older_complete_same_date(session):
    item = Item(source="plaid", institution_name="Broker")
    session.add(item)
    session.flush()
    acct = Account(
        item_id=item.item_id, plaid_account_id="acct-val", name="Taxable", type="investment"
    )
    session.add(acct)
    session.flush()
    target = date(2026, 9, 2)

    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=acct.account_id,
            as_of_date=target,
            as_of_at=datetime.combine(target, time(20), tzinfo=UTC),
            total_value=Decimal("1000.00"),
            cash_value=Decimal("0.00"),
            currency="USD",
            source_kind=AccountValuationSourceKind.PROVIDER_API,
            source_provider="plaid",
            source_reference="ref-complete",
            source_record_id="rec-1",
            source_payload_sha256="a" * 64,
            fetched_at=datetime(2026, 9, 3, 10, tzinfo=UTC),
            is_complete=True,
            is_empty=False,
        ),
    )
    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=acct.account_id,
            as_of_date=target,
            as_of_at=datetime.combine(target, time(20), tzinfo=UTC),
            total_value=Decimal("1000.00"),
            cash_value=Decimal("0.00"),
            currency="USD",
            source_kind=AccountValuationSourceKind.PROVIDER_API,
            source_provider="plaid",
            source_reference="ref-incomplete",
            source_record_id="rec-2",
            source_payload_sha256="b" * 64,
            fetched_at=datetime(2026, 9, 3, 11, tzinfo=UTC),
            is_complete=False,
            is_empty=False,
        ),
    )

    selected = latest_complete_account_valuation_on_or_before(
        session,
        account_id=acct.account_id,
        boundary_date=target,
        earliest_date=target,
    )
    assert selected is None


def test_backup_preserves_labeled_backups_and_sets_restrictive_permissions(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "source.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE proof (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO proof VALUES (1)")

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")
    monkeypatch.setattr(backup, "PROJECT_ROOT", tmp_path)
    from portfolio_tracker.config import get_settings

    get_settings.cache_clear()
    try:
        written = backup.run()
    finally:
        get_settings.cache_clear()

    if os.name == "posix":
        assert stat.S_IMODE(written.stat().st_mode) == 0o600

    labeled = tmp_path / "portfolio_2020-01-02T030405.000000Z_pre-0034.db"
    auto_old = tmp_path / "portfolio_2020-01-02T030405.000000Z.db"
    labeled.touch()
    auto_old.touch()
    backup._prune(tmp_path, keep_days=30)  # pyright: ignore[reportPrivateUsage]
    assert labeled.exists()
    assert not auto_old.exists()


def test_benchmarks_missing_adj_close_leaves_total_return_null_and_commits_before_policy_error(
    engine, session, monkeypatch
):
    from sqlalchemy.orm import Session

    day = date(2026, 8, 21)
    session.add(
        PolicyState(
            singleton_id=1,
            revision=1,
            source="ui",
            as_of=datetime(2026, 8, 21, tzinfo=UTC),
            benchmark_status="required",
            benchmark_invalidated_at=datetime(2026, 8, 21, tzinfo=UTC),
        )
    )
    session.add(PolicyWeight(ticker="MISSING_ETF", weight_bps=10000))
    session.commit()

    def _fake_ticker(symbol: str):
        class _T:
            def history(self, **_kwargs):
                if symbol == "SPY":
                    return pd.DataFrame(
                        {"Close": [500.0], "Adj Close": [float("nan")]},
                        index=[pd.Timestamp(day)],
                    )
                return pd.DataFrame()

        return _T()

    monkeypatch.setattr(benchmarks, "SessionLocal", lambda: Session(engine))
    monkeypatch.setattr(benchmarks.yf, "Ticker", _fake_ticker)
    monkeypatch.setattr(benchmarks, "_POLICY_SUPPORTED_HORIZON_DAYS", 0)

    with pytest.raises(benchmarks.PolicyBenchmarkCoverageError):
        benchmarks.run_with_coverage(day, day)

    session.expire_all()
    spy_row = session.execute(
        select(Benchmark).where(Benchmark.symbol == "SPY", Benchmark.date == day)
    ).scalar_one_or_none()
    assert spy_row is not None
    assert spy_row.close == Decimal("500.0")
    assert spy_row.total_return_close is None


def test_schema_migration_snapshot_handles_without_rowid_tables():
    import sqlite3

    from portfolio_tracker.services import schema_migration

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE kv_store (k TEXT PRIMARY KEY, v TEXT NOT NULL) WITHOUT ROWID")
        conn.execute("INSERT INTO kv_store (k, v) VALUES ('b', '2'), ('a', '1')")
        snap = schema_migration.snapshot(conn)
        assert "kv_store" in snap.tables
        assert len(snap.content["kv_store"]) == 64
    finally:
        conn.close()
