"""Immutable capture store, version diffing, O(Changes) intervals, SnapTrade isolation, and locks."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from portfolio_tracker import snaptrade_client
from portfolio_tracker.crypto import encrypt_token
from portfolio_tracker.db import configure_sqlite_engine
from portfolio_tracker.models import (
    Account,
    Base,
    CashFlowSourceAttestation,
    CashFlowSourceAttestationEventLink,
    CashFlowSourceEvent,
    HoldingCaptureRow,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    ProviderRecordVersion,
    RawCaptureBatch,
    Security,
    SnapTradeUser,
    SourceEventMembershipInterval,
)
from portfolio_tracker.plaid_client import (
    PlaidAccount,
    PlaidHolding,
    PlaidInvestmentTransaction,
    PlaidSecurity,
)
from portfolio_tracker.provider_delivery import build_provider_delivery_metadata
from portfolio_tracker.services.canonical_identity import sync_canonical_identities
from portfolio_tracker.services.capture_store import (
    compact_attestation_event_links_to_intervals,
    record_holdings_capture,
    record_transactions_capture_and_diff,
    update_source_event_membership_intervals,
)
from portfolio_tracker.services.provider_transaction_provenance import (
    ProviderAccountTransactionCapture,
    persist_provider_account_attestation,
)
from portfolio_tracker.services.refresh import RefreshAlreadyRunningError, acquire_refresh_lock
from portfolio_tracker.services.snaptrade_sync import SnapTradeProfile, sync_profile
from portfolio_tracker.snaptrade_client import (
    SnapTradeBrokerageAuthorization,
    SnapTradeHoldingsResponse,
    SnapTradeTransactionsResponse,
)


def _make_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    return Session(engine)


def test_holdings_capture_is_immutable_same_day_and_sanitized() -> None:
    session = _make_session()
    try:
        sec = Security(plaid_security_id="ps-1", ticker="AAAA", is_cash_equivalent=False)
        session.add(sec)
        session.flush()

        h1 = PlaidHolding(
            plaid_account_id="pa-1",
            plaid_security_id="ps-1",
            quantity=Decimal("10"),
            institution_price=Decimal("100"),
            institution_value=Decimal("1000"),
            cost_basis=Decimal("900"),
            currency="USD",
        )
        h2 = PlaidHolding(
            plaid_account_id="pa-1",
            plaid_security_id="ps-1",
            quantity=Decimal("10"),
            institution_price=Decimal("105"),
            institution_value=Decimal("1050"),
            cost_basis=Decimal("900"),
            currency="USD",
        )
        c1 = record_holdings_capture(
            session,
            provider="plaid",
            account_id=None,
            provider_account_id="pa-1",
            captured_at=datetime(2026, 7, 23, 12, 0, tzinfo=UTC),
            holdings=[h1],
            security_ids_by_provider_id={"ps-1": sec.security_id},
            cash_value=Decimal("50"),
            cash_semantics="buying_power",
        )
        c2 = record_holdings_capture(
            session,
            provider="plaid",
            account_id=None,
            provider_account_id="pa-1",
            captured_at=datetime(2026, 7, 23, 18, 0, tzinfo=UTC),
            holdings=[h2],
            security_ids_by_provider_id={"ps-1": sec.security_id},
            cash_value=Decimal("50"),
            cash_semantics="buying_power",
        )
        session.commit()

        assert c1 != c2
        batches = list(
            session.scalars(select(RawCaptureBatch).order_by(RawCaptureBatch.capture_id))
        )
        assert len(batches) == 2
        rows = list(
            session.scalars(select(HoldingCaptureRow).order_by(HoldingCaptureRow.capture_id))
        )
        assert [r.value_micros for r in rows] == [Decimal("1000.000000"), Decimal("1050.000000")]
        assert "secret" not in batches[0].sanitized_payload_json.lower()
    finally:
        session.close()


def test_transaction_version_diff_tracks_new_unchanged_restated_and_withdrawn() -> None:
    session = _make_session()
    try:
        win_start = date(2026, 6, 1)
        win_end = date(2026, 7, 23)
        tx_edge = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="tx-edge",
            plaid_account_id="pa-1",
            plaid_security_id=None,
            date=date(2026, 6, 3),  # Inside 5-day edge buffer -> never withdrawn
            name="Edge deposit",
            quantity=Decimal(0),
            amount=Decimal("100"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        tx_mid = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="tx-mid",
            plaid_account_id="pa-1",
            plaid_security_id=None,
            date=date(2026, 7, 10),
            name="Mid deposit",
            quantity=Decimal(0),
            amount=Decimal("200"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        tx_restate = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="tx-restate",
            plaid_account_id="pa-1",
            plaid_security_id=None,
            date=date(2026, 7, 12),
            name="Fee",
            quantity=Decimal(0),
            amount=Decimal("5"),
            type="fee",
            subtype="fee",
            currency="USD",
        )

        # Delivery 1: 3 new versions
        d1 = record_transactions_capture_and_diff(
            session,
            provider="plaid",
            account_id=None,
            provider_account_id="pa-1",
            window_start=win_start,
            window_end=win_end,
            captured_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
            transactions=[tx_edge, tx_mid, tx_restate],
            is_complete=True,
        )
        assert (
            d1.new_versions,
            d1.unchanged_versions,
            d1.restated_versions,
            d1.withdrawn_versions,
        ) == (3, 0, 0, 0)

        # Delivery 2: identical -> 0 new rows, 3 unchanged
        d2 = record_transactions_capture_and_diff(
            session,
            provider="plaid",
            account_id=None,
            provider_account_id="pa-1",
            window_start=win_start,
            window_end=win_end,
            captured_at=datetime(2026, 7, 21, 12, 0, tzinfo=UTC),
            transactions=[tx_edge, tx_mid, tx_restate],
            is_complete=True,
        )
        assert (
            d2.new_versions,
            d2.unchanged_versions,
            d2.restated_versions,
            d2.withdrawn_versions,
        ) == (0, 3, 0, 0)

        # Delivery 3: tx_edge & tx_mid absent; tx_restate amount changed -> 1 restated, 1 withdrawn (edge kept open)
        tx_restate_v2 = tx_restate.model_copy(update={"amount": Decimal("6")})
        d3 = record_transactions_capture_and_diff(
            session,
            provider="plaid",
            account_id=None,
            provider_account_id="pa-1",
            window_start=win_start,
            window_end=win_end,
            captured_at=datetime(2026, 7, 22, 12, 0, tzinfo=UTC),
            transactions=[tx_restate_v2],
            is_complete=True,
        )
        session.commit()
        assert (
            d3.new_versions,
            d3.unchanged_versions,
            d3.restated_versions,
            d3.withdrawn_versions,
        ) == (0, 0, 1, 1)

        versions = list(
            session.scalars(
                select(ProviderRecordVersion).order_by(
                    ProviderRecordVersion.record_id, ProviderRecordVersion.version_seq
                )
            )
        )
        by_id: dict[str, list[ProviderRecordVersion]] = {}
        for v in versions:
            by_id.setdefault(v.record_id, []).append(v)

        assert by_id["tx-edge"][0].closed_reason is None
        assert by_id["tx-mid"][0].closed_reason == "withdrawn"
        assert len(by_id["tx-restate"]) == 2
        assert by_id["tx-restate"][0].closed_reason == "restated"
        assert by_id["tx-restate"][1].closed_reason is None
        assert json.loads(by_id["tx-restate"][1].sanitized_payload_json)["amount"] == "6"
    finally:
        session.close()


def test_source_event_membership_intervals_stay_o_events_across_repeated_deliveries() -> None:
    session = _make_session()
    try:
        item = Item(
            source="plaid", plaid_item_id="i-int", institution_name="B", is_data_active=True
        )
        session.add(item)
        session.flush()
        acct = Account(
            item_id=item.item_id,
            plaid_account_id="a-int",
            name="Acct",
            type="investment",
        )
        session.add(acct)
        session.flush()

        att_ids: list[int] = []
        event_ids = [f"{i:064x}" for i in range(1, 6)]
        now = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)
        for seq in range(1, 6):
            att = CashFlowSourceAttestation(
                attestation_key=f"att-int-{seq}",
                account_id=acct.account_id,
                coverage_start=date(2026, 6, 1),
                coverage_end=date(2026, 7, 22),
                source_type="provider_api",
                source_reference=f"ref-{seq}",
                source_sha256=f"{seq:064x}",
                captured_at=now,
                methodology_version="2",
            )
            session.add(att)
            session.flush()
            att_ids.append(att.attestation_id)
            if seq == 1:
                for ev_id in event_ids:
                    session.add(
                        CashFlowSourceEvent(
                            source_event_id=ev_id,
                            attestation_id=att.attestation_id,
                            source_record_id=ev_id[-8:],
                            source_locator_kind="provider_record",
                            source_locator=f"provider:{ev_id[-8:]}",
                            source_row_sha256=ev_id,
                            activity_date=date(2026, 7, 1),
                            source_amount=Decimal("10"),
                            source_amount_sign_basis="provider_reported",
                            currency="USD",
                        )
                    )
            for ev_id in event_ids:
                session.add(
                    CashFlowSourceAttestationEventLink(
                        attestation_id=att.attestation_id,
                        source_event_id=ev_id,
                    )
                )
        session.commit()

        # 5 deliveries x 5 events = 25 legacy link rows -> compacts to just 5 open interval rows.
        opened = compact_attestation_event_links_to_intervals(session)
        session.commit()
        assert opened == 5

        intervals = list(session.scalars(select(SourceEventMembershipInterval)))
        assert len(intervals) == 5
        assert all(
            i.first_delivery_seq == att_ids[0] and i.last_delivery_seq == att_ids[-1] and i.is_open
            for i in intervals
        )

        # Next delivery drops 1 event inside coverage window -> closes that 1 interval.
        opened2, closed2 = update_source_event_membership_intervals(
            session,
            account_id=acct.account_id,
            source_provider="provider_api",
            delivery_seq=att_ids[-1] + 1,
            event_ids=event_ids[:-1],
            coverage_start=date(2026, 6, 1),
            coverage_end=date(2026, 7, 22),
            event_dates={ev_id: date(2026, 7, 1) for ev_id in event_ids},
        )
        assert (opened2, closed2) == (0, 1)
    finally:
        session.close()


def test_snaptrade_per_account_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _make_session()
    try:
        session.add(
            SnapTradeUser(
                user_id="local-primary-snaptrade",
                user_secret_encrypted=encrypt_token("synthetic-secret"),
            )
        )
        session.commit()

        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-1",
            brokerage_name="Broker B",
            disabled=False,
        )
        acct_ok = PlaidAccount(
            plaid_account_id="st-ok",
            name="Healthy Acct",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )
        acct_bad = PlaidAccount(
            plaid_account_id="st-bad",
            name="Failing Acct",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )

        monkeypatch.setattr(snaptrade_client, "list_brokerage_authorizations", lambda _c: [auth])
        monkeypatch.setattr(
            snaptrade_client,
            "list_all_user_accounts",
            lambda _c: {"auth-1": [("st-ok", acct_ok), ("st-bad", acct_bad)]},
        )

        def fake_get_holdings(_c: object, account_id: str) -> SnapTradeHoldingsResponse:
            if account_id == "st-bad":
                raise RuntimeError("broker 502 for st-bad")
            return SnapTradeHoldingsResponse(
                accounts=[acct_ok],
                securities=[
                    PlaidSecurity(plaid_security_id="st-s1", ticker="AAAA", name="Alpha", type="cs")
                ],
                holdings=[
                    PlaidHolding(
                        plaid_account_id="st-ok",
                        plaid_security_id="st-s1",
                        quantity=Decimal("2"),
                        institution_price=Decimal("50"),
                        institution_value=Decimal("100"),
                        cost_basis=Decimal("90"),
                        currency="USD",
                    )
                ],
            )

        def fake_get_activities(
            _c: object, _aid: str, _start: date, _end: date
        ) -> SnapTradeTransactionsResponse:
            return SnapTradeTransactionsResponse(
                accounts=[acct_ok],
                securities=[],
                transactions=[],
                total_transactions=0,
                delivery=build_provider_delivery_metadata(
                    provider="snaptrade",
                    source_format="snaptrade_account_activities_api",
                    parser_version="snaptrade_account_activity.v3",
                    requested_start_date=_start,
                    requested_end_date=_end,
                    page_count=1,
                    provider_reported_total=0,
                    record_ids=(),
                    normalized_records=(),
                ),
            )

        monkeypatch.setattr(snaptrade_client, "get_holdings", fake_get_holdings)
        monkeypatch.setattr(snaptrade_client, "get_account_activities", fake_get_activities)

        res = sync_profile(
            session,
            SnapTradeProfile.PRIMARY,
            lookback_days=30,
            refresh_daily_values=False,
            isolate_account_errors=True,
        )
        assert res.accounts_synced == 1
        assert res.accounts_failed == 1
        assert res.holdings_written == 1
        assert session.query(RawCaptureBatch).count() == 2  # 1 holdings + 1 transactions for st-ok
    finally:
        session.close()


def test_refresh_file_lock_prevents_concurrent_overlap(tmp_path: Path) -> None:
    lock_file = tmp_path / "portfolio.db.refresh.lock"
    with (
        acquire_refresh_lock(lock_file),
        pytest.raises(RefreshAlreadyRunningError),
        acquire_refresh_lock(lock_file),
    ):
        pass
    # After exit, lock is released cleanly and can be reacquired.
    with acquire_refresh_lock(lock_file):
        assert lock_file.exists()


def test_production_withdrawal_closes_interval_and_backfill_shares_provider_key() -> None:
    """Withdrawing a transaction through persist_provider_account_attestation closes
    its SourceEventMembershipInterval, and running backfill + live delivery never
    creates duplicate open intervals."""
    session = _make_session()
    try:
        item = Item(
            source="plaid",
            plaid_item_id="i-prod-int",
            institution_name="Broker A",
            is_data_active=True,
        )
        session.add(item)
        session.flush()
        acct = Account(
            item_id=item.item_id,
            plaid_account_id="pa-prod-int",
            name="Brokerage",
            type="investment",
        )
        session.add(acct)
        session.flush()

        tx1 = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="tx-stay",
            plaid_account_id="pa-prod-int",
            plaid_security_id=None,
            date=date(2026, 7, 5),
            name="ACH Deposit",
            quantity=Decimal(0),
            amount=Decimal("500"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        tx2 = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="tx-withdraw",
            plaid_account_id="pa-prod-int",
            plaid_security_id=None,
            date=date(2026, 7, 10),
            name="ACH Withdrawal",
            quantity=Decimal(0),
            amount=Decimal("200"),
            type="cash",
            subtype="withdrawal",
            currency="USD",
        )
        for tx in (tx1, tx2):
            session.add(
                InvestmentTransaction(
                    plaid_investment_transaction_id=tx.plaid_investment_transaction_id,
                    account_id=acct.account_id,
                    security_id=None,
                    date=tx.date,
                    name=tx.name,
                    quantity=tx.quantity,
                    amount=tx.amount,
                    type=tx.type,
                    subtype=tx.subtype,
                    currency=tx.currency,
                )
            )
        session.flush()

        start_d = date(2026, 7, 1)
        end_d = date(2026, 7, 22)
        del1 = build_provider_delivery_metadata(
            provider="plaid",
            source_format="plaid_investment_transactions_api",
            parser_version="plaid_investment_tx.v3",
            requested_start_date=start_d,
            requested_end_date=end_d,
            page_count=1,
            provider_reported_total=2,
            record_ids=[tx1.plaid_investment_transaction_id, tx2.plaid_investment_transaction_id],
            normalized_records=[tx1.model_dump(mode="json"), tx2.model_dump(mode="json")],
        )
        persist_provider_account_attestation(
            session,
            ProviderAccountTransactionCapture(
                account_id=acct.account_id,
                provider_account_id="pa-prod-int",
                coverage_start=start_d,
                coverage_end=end_d,
                delivery=del1,
                transactions=(tx1, tx2),
                security_ids_by_provider_id={},
                captured_at=datetime(2026, 7, 21, 12, 0, tzinfo=UTC),
            ),
        )
        session.flush()

        # Run backfill compaction on the same DB — MUST NOT duplicate rows under 'provider_api'
        compact_attestation_event_links_to_intervals(session)
        session.flush()
        after_backfill = list(session.scalars(select(SourceEventMembershipInterval)))
        assert len(after_backfill) == 2
        assert {i.source_provider for i in after_backfill} == {"plaid"}

        # Delivery 2 omits tx2 -> production persistence MUST close tx2's interval
        del2 = build_provider_delivery_metadata(
            provider="plaid",
            source_format="plaid_investment_transactions_api",
            parser_version="plaid_investment_tx.v3",
            requested_start_date=start_d,
            requested_end_date=end_d,
            page_count=1,
            provider_reported_total=1,
            record_ids=[tx1.plaid_investment_transaction_id],
            normalized_records=[tx1.model_dump(mode="json")],
        )
        persist_provider_account_attestation(
            session,
            ProviderAccountTransactionCapture(
                account_id=acct.account_id,
                provider_account_id="pa-prod-int",
                coverage_start=start_d,
                coverage_end=end_d,
                delivery=del2,
                transactions=(tx1,),
                security_ids_by_provider_id={},
                captured_at=datetime(2026, 7, 22, 12, 0, tzinfo=UTC),
            ),
        )
        session.commit()

        intervals = list(session.scalars(select(SourceEventMembershipInterval)))
        assert len(intervals) == 2
        open_intervals = [i for i in intervals if i.is_open]
        closed_intervals = [i for i in intervals if not i.is_open]
        assert len(open_intervals) == 1
        assert len(closed_intervals) == 1
    finally:
        session.close()


def test_split_widened_fetch_failure_skips_short_price_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When widened pre-split history fails, neither the split nor short new-basis prices write."""
    from portfolio_tracker.jobs import prices as prices_job
    from portfolio_tracker.models import Price, StockSplit

    session = _make_session()
    try:
        sec = Security(plaid_security_id="sp-1", ticker="SPLT", is_cash_equivalent=False)
        session.add(sec)
        session.commit()

        monkeypatch.setattr(
            prices_job,
            "_yfinance_batch_download",
            lambda _tickers, _s, _e: (
                {"SPLT": {date(2026, 7, 20): Decimal("25.00")}},
                {"SPLT": {date(2026, 7, 15): Decimal("4")}},
            ),
        )
        monkeypatch.setattr(prices_job, "_yfinance_history", lambda _t, _s, _e: {})

        by_source: dict[str, int] = {}
        written = prices_job._run_batched(  # pyright: ignore[reportPrivateUsage]
            session,
            [(sec, "SPLT")],
            date(2026, 7, 1),
            date(2026, 7, 22),
            deadline=None,
            by_source=by_source,
        )
        assert written == 0
        assert session.query(StockSplit).count() == 0
        assert session.query(Price).count() == 0
    finally:
        session.close()


def test_canonical_accounts_never_silently_merge_two_active_accounts_with_same_mask() -> None:
    session = _make_session()
    try:
        item = Item(
            source="plaid",
            plaid_item_id="i-mask",
            institution_name="Same Bank",
            is_data_active=True,
        )
        session.add(item)
        session.flush()
        a1 = Account(
            item_id=item.item_id,
            plaid_account_id="pa-mask-1",
            name="Checking 1",
            type="investment",
            mask="1234",
        )
        a2 = Account(
            item_id=item.item_id,
            plaid_account_id="pa-mask-2",
            name="Checking 2",
            type="investment",
            mask="1234",
        )
        session.add_all([a1, a2])
        session.commit()

        sync_canonical_identities(session)
        session.commit()

        assert a1.canonical_account_ref_id is not None
        assert a2.canonical_account_ref_id is not None
        assert a1.canonical_account_ref_id != a2.canonical_account_ref_id

        # Deactivating Item 1 closes its provider link; relinking under a new active Item
        # with the same institution + mask recovers the closed canonical account.
        a2_cid = a2.canonical_account_ref_id
        a1_cid = a1.canonical_account_ref_id
        item2 = Item(
            source="plaid",
            plaid_item_id="i-mask-old",
            institution_name="Solo Bank",
            is_data_active=True,
        )
        session.add(item2)
        session.flush()
        solo_old = Account(
            item_id=item2.item_id,
            plaid_account_id="pa-solo-old",
            name="Solo IRA",
            type="investment",
            mask="9876",
        )
        session.add(solo_old)
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        solo_cid = solo_old.canonical_account_ref_id
        assert solo_cid is not None

        item2.is_data_active = False
        session.commit()
        sync_canonical_identities(session)
        session.commit()

        item3 = Item(
            source="plaid",
            plaid_item_id="i-mask-new",
            institution_name="Solo Bank",
            is_data_active=True,
        )
        session.add(item3)
        session.flush()
        solo_relinked = Account(
            item_id=item3.item_id,
            plaid_account_id="pa-solo-new",
            name="Solo IRA",
            type="investment",
            mask="9876",
        )
        session.add(solo_relinked)
        session.commit()
        sync_canonical_identities(session)
        session.commit()

        assert solo_relinked.canonical_account_ref_id == solo_cid
        assert a1_cid != a2_cid

        # Reactivating Item 2 while Item 3 is STILL active on solo_cid MUST NOT leave
        # two active accounts sharing one CanonicalAccount: solo_old gets a separate ID.
        item2.is_data_active = True
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        assert solo_relinked.canonical_account_ref_id == solo_cid
        assert solo_old.canonical_account_ref_id is not None
        assert solo_old.canonical_account_ref_id != solo_cid
    finally:
        session.close()


def test_snaptrade_sync_survives_concurrent_writer_during_fetch_and_respects_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent SQLite commit landing during SnapTrade network I/O must NOT cause
    SQLITE_BUSY_SNAPSHOT, and a disabled/gapped authorization must NOT falsely mark
    prior record versions as withdrawn."""
    db_path = tmp_path / "snap_wal.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    try:
        with factory() as s:
            s.add(
                SnapTradeUser(
                    user_id="local-primary-snaptrade",
                    user_secret_encrypted=encrypt_token("synthetic-secret"),
                )
            )
            s.commit()

        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-wal",
            brokerage_name="Broker B",
            disabled=False,
        )
        acct = PlaidAccount(
            plaid_account_id="st-wal-1",
            name="Brokerage",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )
        tx_mid = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="st-tx-1",
            plaid_account_id="st-wal-1",
            plaid_security_id=None,
            date=date.today(),
            name="ACH Deposit",
            quantity=Decimal(0),
            amount=Decimal("100"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )

        concurrent_written = {"done": False}

        def fake_holdings(_c: object, _aid: str) -> SnapTradeHoldingsResponse:
            if not concurrent_written["done"]:
                concurrent_written["done"] = True
                # External connection commits while sync_profile is mid-fetch!
                ext = sqlite3.connect(db_path)
                try:
                    ext.execute(
                        "INSERT INTO items (source, plaid_item_id, institution_name, is_data_active) "
                        "VALUES ('plaid', 'concurrent-item', 'Other', 1)"
                    )
                    ext.commit()
                finally:
                    ext.close()
            return SnapTradeHoldingsResponse(accounts=[acct], securities=[], holdings=[])

        def fake_activities(
            _c: object, _aid: str, start: date, end: date
        ) -> SnapTradeTransactionsResponse:
            txs = [tx_mid] if not auth.disabled else []
            return SnapTradeTransactionsResponse(
                accounts=[acct],
                securities=[],
                transactions=txs,
                total_transactions=len(txs),
                delivery=build_provider_delivery_metadata(
                    provider="snaptrade",
                    source_format="snaptrade_account_activities_api",
                    parser_version="snaptrade_account_activity.v3",
                    requested_start_date=start,
                    requested_end_date=end,
                    page_count=1,
                    provider_reported_total=len(txs),
                    record_ids=[t.plaid_investment_transaction_id for t in txs],
                    normalized_records=[t.model_dump(mode="json") for t in txs],
                ),
            )

        monkeypatch.setattr(snaptrade_client, "list_brokerage_authorizations", lambda _c: [auth])
        monkeypatch.setattr(
            snaptrade_client,
            "list_all_user_accounts",
            lambda _c: {"auth-wal": [("st-wal-1", acct)]},
        )
        monkeypatch.setattr(snaptrade_client, "get_holdings", fake_holdings)
        monkeypatch.setattr(snaptrade_client, "get_account_activities", fake_activities)

        with factory() as s:
            res1 = sync_profile(
                s, SnapTradeProfile.PRIMARY, lookback_days=30, refresh_daily_values=False
            )
            assert res1.transactions_written == 1

        # Delivery 2: authorization is disabled -> empty page set creates a full-window
        # history gap and MUST NOT falsely mark st-tx-1 as withdrawn.
        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-wal",
            brokerage_name="Broker B",
            disabled=True,
        )
        with factory() as s:
            sync_profile(
                s, SnapTradeProfile.PRIMARY, lookback_days=30, refresh_daily_values=False
            )
            v = s.scalars(
                select(ProviderRecordVersion).where(ProviderRecordVersion.record_id == "st-tx-1")
            ).one()
            assert v.closed_reason is None

        # Delivery 3: authorization recovers -> tx_mid is delivered again; live intervals
        # must match compaction rebuild bit-for-bit with 0 legacy link rows written.
        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-wal",
            brokerage_name="Broker B",
            disabled=False,
        )
        with factory() as s:
            sync_profile(
                s, SnapTradeProfile.PRIMARY, lookback_days=31, refresh_daily_values=False
            )
            assert s.query(CashFlowSourceAttestationEventLink).count() == 0
            live_intervals = [
                (
                    row.account_id,
                    row.source_provider,
                    row.source_event_id,
                    row.first_delivery_seq,
                    row.last_delivery_seq,
                    row.is_open,
                )
                for row in s.scalars(
                    select(SourceEventMembershipInterval).order_by(
                        SourceEventMembershipInterval.account_id,
                        SourceEventMembershipInterval.source_event_id,
                        SourceEventMembershipInterval.first_delivery_seq,
                    )
                ).all()
            ]
            assert len(live_intervals) == 2
            assert live_intervals[0][5] is False
            assert live_intervals[1][5] is True

            # Compaction rebuild must match live intervals identically and be idempotent.
            compact_attestation_event_links_to_intervals(s)
            compact_attestation_event_links_to_intervals(s)
            s.commit()
            rebuilt_intervals = [
                (
                    row.account_id,
                    row.source_provider,
                    row.source_event_id,
                    row.first_delivery_seq,
                    row.last_delivery_seq,
                    row.is_open,
                )
                for row in s.scalars(
                    select(SourceEventMembershipInterval).order_by(
                        SourceEventMembershipInterval.account_id,
                        SourceEventMembershipInterval.source_event_id,
                        SourceEventMembershipInterval.first_delivery_seq,
                    )
                ).all()
            ]
            assert rebuilt_intervals == live_intervals
            assert s.query(CashFlowSourceAttestationEventLink).count() == 0
    finally:
        engine.dispose()


def test_snaptrade_persist_savepoint_isolation_and_daily_refresh_failure_count(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Under isolate_account_errors=True, a write-time ProviderTransactionConflictError
    without a correction plan rolls back ONLY the failing account via SAVEPOINT,
    commits healthy siblings, populates sanitized account_failures, and increments
    daily_refresh's failure counter."""
    from types import SimpleNamespace

    from portfolio_tracker.jobs import daily_refresh
    from portfolio_tracker.services import snaptrade_sync
    from portfolio_tracker.services.provider_transaction_provenance import (
        ProviderTransactionConflictError,
    )

    session = _make_session()
    try:
        session.add(
            SnapTradeUser(
                user_id="local-primary-snaptrade",
                user_secret_encrypted=encrypt_token("synthetic-secret"),
            )
        )
        session.commit()

        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-iso",
            brokerage_name="Broker Iso",
            disabled=False,
        )
        acct_bad = PlaidAccount(
            plaid_account_id="st-bad-persist",
            name="Bad Persist Acct",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )
        acct_ok = PlaidAccount(
            plaid_account_id="st-ok-persist",
            name="Good Persist Acct",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )
        monkeypatch.setattr(snaptrade_client, "list_brokerage_authorizations", lambda _c: [auth])
        monkeypatch.setattr(
            snaptrade_client,
            "list_all_user_accounts",
            lambda _c: {"auth-iso": [("st-bad-persist", acct_bad), ("st-ok-persist", acct_ok)]},
        )
        monkeypatch.setattr(
            snaptrade_client,
            "get_holdings",
            lambda _c, aid: SnapTradeHoldingsResponse(
                accounts=[acct_bad if aid == "st-bad-persist" else acct_ok],
                securities=[
                    PlaidSecurity(
                        plaid_security_id=f"sec-{aid}",
                        ticker="AAAA",
                        name="Alpha",
                        type="cs",
                    )
                ],
                holdings=[
                    PlaidHolding(
                        plaid_account_id=aid,
                        plaid_security_id=f"sec-{aid}",
                        quantity=Decimal("2"),
                        institution_price=Decimal("50"),
                        institution_value=Decimal("100"),
                        cost_basis=Decimal("90"),
                        currency="USD",
                    )
                ],
            ),
        )
        monkeypatch.setattr(
            snaptrade_client,
            "get_account_activities",
            lambda _c, aid, start, end: SnapTradeTransactionsResponse(
                accounts=[acct_bad if aid == "st-bad-persist" else acct_ok],
                securities=[],
                transactions=[],
                total_transactions=0,
                delivery=build_provider_delivery_metadata(
                    provider="snaptrade",
                    source_format="snaptrade_account_activities_api",
                    parser_version="snaptrade_account_activity.v3",
                    requested_start_date=start,
                    requested_end_date=end,
                    page_count=1,
                    provider_reported_total=0,
                    record_ids=(),
                    normalized_records=(),
                ),
            ),
        )

        real_persist = snaptrade_sync.persist_provider_account_attestation_with_correction_approvals

        def flaky_persist(
            sess: Session,
            capture: ProviderAccountTransactionCapture,
            approvals: object,
        ) -> object:
            if capture.provider_account_id == "st-bad-persist":
                raise ProviderTransactionConflictError("unplanned conflict without plan")
            return real_persist(sess, capture, approvals)  # type: ignore[arg-type]

        monkeypatch.setattr(
            snaptrade_sync,
            "persist_provider_account_attestation_with_correction_approvals",
            flaky_persist,
        )

        res = sync_profile(
            session,
            SnapTradeProfile.PRIMARY,
            lookback_days=30,
            refresh_daily_values=False,
            isolate_account_errors=True,
        )
        assert res.accounts_synced == 1
        assert res.accounts_failed == 1
        assert len(res.account_failures) == 1
        fail = res.account_failures[0]
        assert fail.stage == "persist"
        assert fail.error_type == "ProviderTransactionConflictError"
        assert fail.reason_code == "provider_conflict"
        assert fail.account_ref.startswith("acct-")
        assert "st-bad-persist" not in fail.account_ref

        # Uncorrectable conflict rolls back normalized holdings for st-bad-persist via
        # Stage B SAVEPOINT, while Stage A immutable RawCaptureBatch evidence survives
        # and healthy sibling st-ok-persist commits completely.
        saved_accounts = sorted(a.plaid_account_id for a in session.scalars(select(Account)))
        assert saved_accounts == ["st-bad-persist", "st-ok-persist"]
        bad_acct_row = session.scalars(
            select(Account).where(Account.plaid_account_id == "st-bad-persist")
        ).one()
        ok_acct_row = session.scalars(
            select(Account).where(Account.plaid_account_id == "st-ok-persist")
        ).one()
        assert (
            session.query(HoldingSnapshot)
            .filter_by(account_id=bad_acct_row.account_id)
            .count()
            == 0
        )
        assert (
            session.query(HoldingSnapshot)
            .filter_by(account_id=ok_acct_row.account_id)
            .count()
            == 1
        )
        # Stage A preserved raw captures for both accounts (2 batches per account = 4).
        assert session.query(RawCaptureBatch).count() == 4

        # Verify daily_refresh increments failures when accounts_failed > 0 and prints sanitized refs.
        from portfolio_tracker.jobs import backfill, benchmarks, classify_securities, prices, snapshot

        monkeypatch.setattr(daily_refresh, "_safe_start_run", lambda: None)
        monkeypatch.setattr(daily_refresh, "_data_quality_state_path", lambda: None)
        monkeypatch.setattr(snapshot, "run", lambda: 0)
        monkeypatch.setattr(
            backfill,
            "run_with_delivery_receipts",
            lambda **_k: backfill.BackfillRunResult(rows_written=0, item_receipts=()),
        )
        monkeypatch.setattr(
            backfill,
            "check_withdrawn_transactions",
            lambda _d: backfill.WithdrawalCheckResult(0, 0, 0),
        )
        monkeypatch.setattr(daily_refresh.reconcile_option_direction, "run", lambda *_a: 0)
        monkeypatch.setattr(daily_refresh.daily_values, "run", lambda **_k: 0)
        monkeypatch.setattr(
            benchmarks,
            "run_with_coverage",
            lambda *_a: SimpleNamespace(status="ok", rows_written=0),
        )
        monkeypatch.setattr(prices, "run", lambda *_a: (0, {}))
        monkeypatch.setattr(
            classify_securities, "run", lambda **_k: {"classified": 0, "no_data": 0}
        )
        monkeypatch.setattr(
            daily_refresh,
            "sync_profile",
            lambda _s, profile, **_k: (
                res
                if profile == SnapTradeProfile.PRIMARY
                else (_ for _ in ()).throw(
                    snaptrade_sync.SnapTradeProfileNotRegisteredError("not configured")
                )
            ),
        )
        monkeypatch.setattr(
            daily_refresh,
            "publish_atomic",
            lambda _s: SimpleNamespace(
                published_revision="rev-test",
                publication=SimpleNamespace(account_days_written=0, external_flows_written=0),
            ),
        )

        failures = daily_refresh._run_locked(dq_state_path=None)  # pyright: ignore[reportPrivateUsage]
        out = capsys.readouterr().out
        assert failures == 1
        assert fail.account_ref in out
        assert "ProviderTransactionConflictError / provider_conflict" in out
        assert "st-bad-persist" not in out
    finally:
        session.close()


def test_snaptrade_correctable_restatement_conflict_keeps_holdings_captures_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under isolate_account_errors=True, a correctable ProviderTransactionConflictError
    (correction_plan is not None) caused by a broker restatement must STILL preserve the
    account's updated HoldingSnapshot, immutable RawCaptureBatch rows, and 'restated'
    ProviderRecordVersion while incrementing accounts_failed and recording account_failures."""
    session = _make_session()
    try:
        session.add(
            SnapTradeUser(
                user_id="local-primary-snaptrade",
                user_secret_encrypted=encrypt_token("synthetic-secret"),
            )
        )
        session.commit()

        auth = SnapTradeBrokerageAuthorization(
            authorization_id="auth-rest",
            brokerage_name="Broker Restate",
            disabled=False,
        )
        acct = PlaidAccount(
            plaid_account_id="st-restate-1",
            name="Restated Acct",
            type="brokerage",
            subtype="brokerage",
            currency="USD",
        )
        tx_v1 = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="st-rest-tx-1",
            plaid_account_id="st-restate-1",
            plaid_security_id=None,
            date=date.today(),
            name="ACH Deposit",
            quantity=Decimal(0),
            amount=Decimal("100"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        tx_v2 = PlaidInvestmentTransaction(
            plaid_investment_transaction_id="st-rest-tx-1",
            plaid_account_id="st-restate-1",
            plaid_security_id=None,
            date=date.today(),
            name="ACH Deposit",
            quantity=Decimal(0),
            amount=Decimal("125"),
            type="cash",
            subtype="deposit",
            currency="USD",
        )
        state = {"tx": tx_v1, "qty": Decimal("2")}

        monkeypatch.setattr(snaptrade_client, "list_brokerage_authorizations", lambda _c: [auth])
        monkeypatch.setattr(
            snaptrade_client,
            "list_all_user_accounts",
            lambda _c: {"auth-rest": [("st-restate-1", acct)]},
        )
        monkeypatch.setattr(
            snaptrade_client,
            "get_holdings",
            lambda _c, _aid: SnapTradeHoldingsResponse(
                accounts=[acct],
                securities=[
                    PlaidSecurity(
                        plaid_security_id="sec-rest-1",
                        ticker="AAAA",
                        name="Alpha",
                        type="cs",
                    )
                ],
                holdings=[
                    PlaidHolding(
                        plaid_account_id="st-restate-1",
                        plaid_security_id="sec-rest-1",
                        quantity=state["qty"],
                        institution_price=Decimal("50"),
                        institution_value=state["qty"] * Decimal("50"),
                        cost_basis=Decimal("90"),
                        currency="USD",
                    )
                ],
            ),
        )
        monkeypatch.setattr(
            snaptrade_client,
            "get_account_activities",
            lambda _c, _aid, start, end: SnapTradeTransactionsResponse(
                accounts=[acct],
                securities=[],
                transactions=[state["tx"]],
                total_transactions=1,
                delivery=build_provider_delivery_metadata(
                    provider="snaptrade",
                    source_format="snaptrade_account_activities_api",
                    parser_version="snaptrade_account_activity.v3",
                    requested_start_date=start,
                    requested_end_date=end,
                    page_count=1,
                    provider_reported_total=1,
                    record_ids=[state["tx"].plaid_investment_transaction_id],
                    normalized_records=[state["tx"].model_dump(mode="json")],
                ),
            ),
        )

        # Delivery 1: initial clean sync
        r1 = sync_profile(
            session,
            SnapTradeProfile.PRIMARY,
            lookback_days=30,
            refresh_daily_values=False,
            isolate_account_errors=True,
        )
        assert r1.accounts_synced == 1
        assert r1.accounts_failed == 0

        # Delivery 2: broker restates tx amount ($100 -> $125) AND holdings qty rises (2 -> 5).
        # Must trigger correctable conflict, record failure, AND keep updated holdings +
        # raw captures + restated ProviderRecordVersion!
        state["tx"] = tx_v2
        state["qty"] = Decimal("5")
        r2 = sync_profile(
            session,
            SnapTradeProfile.PRIMARY,
            lookback_days=30,
            refresh_daily_values=False,
            isolate_account_errors=True,
        )
        assert r2.accounts_failed == 1
        assert len(r2.account_failures) == 1
        assert r2.account_failures[0].reason_code == "provider_conflict"
        assert r2.holdings_written == 1

        snap_after = session.scalars(select(HoldingSnapshot)).one()
        assert snap_after.quantity == Decimal("5")
        assert session.query(RawCaptureBatch).count() == 4
        versions = list(
            session.scalars(
                select(ProviderRecordVersion)
                .where(ProviderRecordVersion.record_id == "st-rest-tx-1")
                .order_by(ProviderRecordVersion.version_seq)
            )
        )
        assert len(versions) == 2
        assert versions[0].closed_reason == "restated"
        assert versions[1].closed_reason is None
    finally:
        session.close()
