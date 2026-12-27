"""Published-ledger shadow parity, CurrentBookV1 invariants, and new /api/v1 endpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from portfolio_tracker.api.main import create_app
from portfolio_tracker.db import get_session
from portfolio_tracker.models import (
    Account,
    AccountValuationSourceKind,
    Base,
    Benchmark,
    CashFlowSourceAttestation,
    HoldingSnapshot,
    InvestmentTransaction,
    Item,
    Price,
    PriceAdjustmentBasis,
    PriceSource,
    RefreshRun,
    RefreshRunStep,
    Security,
)
from portfolio_tracker.services.account_ledger import build_account_ledger
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    record_account_valuation_observation,
)
from portfolio_tracker.services.beta import compute_beta
from portfolio_tracker.services.canonical_identity import sync_canonical_identities
from portfolio_tracker.services.cashflow_source_coverage import canonical_source_event_set_sha256
from portfolio_tracker.services.current_book import build_current_book
from portfolio_tracker.services.drawdown import compute_drawdown
from portfolio_tracker.services.ledger_publication import load_published_ledger, publish_ledger
from portfolio_tracker.services.market_day import is_us_market_session
from portfolio_tracker.services.performance import compute_performance_series
from portfolio_tracker.services.position_alpha import compute_position_alpha
from portfolio_tracker.services.revision import get_portfolio_revision
from portfolio_tracker.services.revision_cache import clear_all_revision_caches

_TODAY = date(2026, 7, 23)
_FRESH = _TODAY - timedelta(days=1)
_SYNC_AT = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _make_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    return Session(engine)


def _seed_parity_book(session: Session) -> dict[str, Account]:
    plaid_item = Item(
        source="plaid",
        plaid_item_id="par-plaid",
        institution_name="Broker A",
        is_data_active=True,
        last_refreshed_at=_SYNC_AT,
    )
    snap_item = Item(
        source="snaptrade",
        snaptrade_authorization_id="par-snap",
        institution_name="Broker B",
        is_data_active=True,
        last_refreshed_at=_SYNC_AT,
    )
    session.add_all([plaid_item, snap_item])
    session.flush()

    roth = Account(
        item_id=plaid_item.item_id,
        plaid_account_id="par-roth",
        name="Roth IRA",
        type="investment",
        subtype="roth ira",
    )
    brokerage = Account(
        item_id=snap_item.item_id,
        plaid_account_id="par-brok",
        name="Brokerage",
        type="brokerage",
        subtype="brokerage",
    )
    session.add_all([roth, brokerage])
    session.flush()

    for idx, acct in enumerate((roth, brokerage), start=1):
        session.add(
            CashFlowSourceAttestation(
                attestation_key=f"par-att-{idx}",
                account_id=acct.account_id,
                coverage_start=_TODAY - timedelta(days=400),
                coverage_end=_TODAY,
                source_type="provider_export",
                broker_archive_coverage="provider_asserted",
                source_reference=f"synthetic:par-{idx}",
                source_sha256=str(idx) * 64,
                captured_at=_SYNC_AT,
                approved_at=_SYNC_AT,
                methodology_version="2",
                account_identity_sha256=str(idx + 2) * 64,
                account_mapping_basis="provider_account_id",
                account_mapping_confidence="exact",
                source_format="synthetic",
                parser_version="test-v1",
                source_timezone="UTC",
                source_row_count=0,
                cashflow_candidate_count=0,
                source_event_set_sha256=canonical_source_event_set_sha256(()),
                manifest_sha256=str(idx + 5) * 64,
            )
        )

    sec_a = Security(
        plaid_security_id="par-sa",
        ticker="AAAA",
        cusip="037833100",
        name="Alpha Corp",
        type="cs",
    )
    sec_a_snap = Security(
        plaid_security_id="par-sa-snap",
        ticker="AAAA",
        cusip="037833100",
        name="Alpha Corp (Snap)",
        type="cs",
    )
    sec_mmf = Security(
        plaid_security_id="par-mmf",
        ticker="SPAXX",
        name="Cash Fund",
        type="oef",
        is_cash_equivalent=True,
    )
    session.add_all([sec_a, sec_a_snap, sec_mmf])
    session.flush()

    # Use fractional shares so >6-decimal precision is exercised on published round-trips.
    session.add_all(
        [
            HoldingSnapshot(
                snapshot_date=_FRESH + timedelta(days=1),
                account_id=roth.account_id,
                security_id=sec_a.security_id,
                quantity=Decimal("10.123456"),
                institution_value=Decimal("1214.814720"),
                cost_basis=Decimal("1000"),
            ),
            HoldingSnapshot(
                snapshot_date=_FRESH + timedelta(days=1),
                account_id=brokerage.account_id,
                security_id=sec_a_snap.security_id,
                quantity=Decimal("5.500000"),
                institution_value=Decimal("660.000000"),
                cost_basis=Decimal("550"),
            ),
            HoldingSnapshot(
                snapshot_date=_FRESH + timedelta(days=1),
                account_id=brokerage.account_id,
                security_id=sec_mmf.security_id,
                quantity=Decimal("250"),
                institution_value=Decimal("250"),
                cost_basis=Decimal("250"),
            ),
        ]
    )
    record_account_valuation_observation(
        session,
        NewAccountValuationObservation(
            account_id=brokerage.account_id,
            as_of_date=_FRESH + timedelta(days=1),
            as_of_at=None,
            total_value=Decimal("910.00"),
            cash_value=Decimal("250.00"),
            currency="USD",
            source_kind=AccountValuationSourceKind.PROVIDER_API,
            source_provider="snaptrade",
            source_reference="synthetic:bal",
            source_record_id="par-brok",
            fetched_at=datetime.combine(
                _FRESH + timedelta(days=1),
                datetime.min.time().replace(hour=5),
                ZoneInfo("America/Los_Angeles"),
            ).astimezone(UTC),
            is_complete=True,
            is_empty=False,
        ),
    )

    hist_start = _TODAY - timedelta(days=400)
    for idx, acct in enumerate((roth, brokerage)):
        session.add(
            InvestmentTransaction(
                plaid_investment_transaction_id=f"par-open-{idx}",
                account_id=acct.account_id,
                security_id=None,
                date=hist_start,
                name="Opening deposit",
                quantity=Decimal(0),
                amount=Decimal("500"),
                type="cash",
                subtype="deposit",
                currency="USD",
            )
        )

    start_365 = _TODAY - timedelta(days=365)
    for offset in range(0, 367):
        d = start_365 + timedelta(days=offset)
        px = Decimal("100.1234") + Decimal(offset) * Decimal("0.0543")
        if offset % 5 == 0 or d in {_FRESH, _TODAY}:
            session.add(
                Price(
                    security_id=sec_a.security_id,
                    date=d,
                    close=px,
                    source=PriceSource.YFINANCE.value,
                    adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
                )
            )
            session.add(
                Price(
                    security_id=sec_a_snap.security_id,
                    date=d,
                    close=px,
                    source=PriceSource.YFINANCE.value,
                    adjustment_basis=PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
                )
            )
        if is_us_market_session(d):
            spy_px = Decimal("100") + Decimal(offset) * Decimal("0.03")
            qqq_px = Decimal("100") + Decimal(offset) * Decimal("0.04")
            session.add_all(
                [
                    Benchmark(symbol="SPY", date=d, close=spy_px),
                    Benchmark(symbol="QQQ", date=d, close=qqq_px),
                ]
            )

    session.commit()
    return {"roth": roth, "brokerage": brokerage}


def test_published_ledger_exact_shadow_parity_and_mutation_fallback() -> None:
    clear_all_revision_caches()
    session = _make_session()
    try:
        accts = _seed_parity_book(session)
        acct_ids = frozenset(a.account_id for a in accts.values())

        # 1. Compute live unmaterialized results BEFORE publish_ledger so we genuinely
        #    compare unmaterialized live paths against the published fast path.
        rev_before = get_portfolio_revision(session)
        live_by_window: dict[int, tuple[object, dict[str, object], dict[str, object], dict[str, object], dict[str, object]]] = {}
        for lookback in (90, 180, 365):
            win_start = _FRESH - timedelta(days=lookback)
            assert (
                load_published_ledger(
                    session,
                    start_date=win_start,
                    end_date=_FRESH,
                    account_ids=acct_ids,
                    expected_input_fingerprint=rev_before.input_fingerprint_sha256,
                )
                is None
            )
            clear_all_revision_caches()
            live_ledger = build_account_ledger(
                session, win_start, _FRESH, account_ids=acct_ids, use_published=False
            )
            live_perf = compute_performance_series(
                session, win_start, _FRESH, Decimal(0), False
            ).model_dump(mode="json")
            live_alpha = compute_position_alpha(session, win_start, _FRESH).model_dump(mode="json")
            live_beta = compute_beta(
                session, win_start, _FRESH, "SPY", None, False, Decimal(0)
            ).model_dump(mode="json")
            live_dd = compute_drawdown(session, win_start, _FRESH, Decimal(0), False).model_dump(
                mode="json"
            )
            live_by_window[lookback] = (live_ledger, live_perf, live_alpha, live_beta, live_dd)

        # 2. Publish over the full 365+ day span and assert published fast-path parity
        publish_ledger(session, start_date=_TODAY - timedelta(days=370), end_date=_FRESH)
        session.commit()
        clear_all_revision_caches()

        for lookback in (90, 180, 365):
            win_start = _FRESH - timedelta(days=lookback)
            live_ledger_obj, live_perf, live_alpha, live_beta, live_dd = live_by_window[lookback]
            rev = get_portfolio_revision(session)
            assert (
                load_published_ledger(
                    session,
                    start_date=win_start,
                    end_date=_FRESH,
                    account_ids=acct_ids,
                    expected_input_fingerprint=rev.input_fingerprint_sha256,
                )
                is not None
            )

            clear_all_revision_caches()
            pub_ledger = build_account_ledger(
                session, win_start, _FRESH, account_ids=acct_ids, use_published=True
            )
            for aid in acct_ids:
                for d, live_day in live_ledger_obj.days[aid].items():  # type: ignore[attr-defined]
                    pub_day = pub_ledger.days[aid][d]
                    assert pub_day.value == live_day.value
                    assert pub_day.cash == live_day.cash
                    assert pub_day.error_usd == live_day.error_usd
                    assert pub_day.method == live_day.method
                    assert pub_day.positions == live_day.positions
                    assert pub_day.position_values == live_day.position_values

            # End-to-end analytics shadow parity (including exact receipt calculation_id)
            clear_all_revision_caches()
            pub_perf = compute_performance_series(
                session, win_start, _FRESH, Decimal(0), False
            ).model_dump(mode="json")
            pub_alpha = compute_position_alpha(session, win_start, _FRESH).model_dump(mode="json")
            pub_beta = compute_beta(
                session, win_start, _FRESH, "SPY", None, False, Decimal(0)
            ).model_dump(mode="json")
            pub_dd = compute_drawdown(session, win_start, _FRESH, Decimal(0), False).model_dump(
                mode="json"
            )

            assert pub_perf == live_perf
            assert pub_alpha == live_alpha
            assert pub_beta == live_beta
            assert pub_dd == live_dd

        # Mutate an input row without republishing -> published load fails closed to live.
        before_val = build_account_ledger(
            session, _FRESH, _FRESH, account_ids=acct_ids, use_published=False
        ).day(accts["roth"].account_id, _FRESH).value
        snap = session.query(HoldingSnapshot).filter_by(account_id=accts["roth"].account_id).one()
        snap.quantity = Decimal("20.000000")
        snap.institution_value = Decimal("2400.00")
        session.commit()
        clear_all_revision_caches()

        new_rev = get_portfolio_revision(session)
        assert (
            load_published_ledger(
                session,
                start_date=_FRESH - timedelta(days=90),
                end_date=_FRESH,
                account_ids=acct_ids,
                expected_input_fingerprint=new_rev.input_fingerprint_sha256,
            )
            is None
        )
        live_after = build_account_ledger(
            session, _FRESH, _FRESH, account_ids=acct_ids, use_published=True
        )
        assert live_after.day(accts["roth"].account_id, _FRESH).value > before_val
        assert live_after.day(accts["roth"].account_id, _FRESH).positions["AAAA"] == Decimal("20.000000")
    finally:
        session.close()


def test_account_day_window_independence_and_manual_origin_downgrade() -> None:
    clear_all_revision_caches()
    session = _make_session()
    try:
        accts = _seed_parity_book(session)
        acct_ids = frozenset(a.account_id for a in accts.values())
        d_target = _FRESH - timedelta(days=10)

        narrow = build_account_ledger(
            session, d_target, d_target, account_ids=acct_ids, use_published=False
        )
        wide = build_account_ledger(
            session, _FRESH - timedelta(days=120), _FRESH, account_ids=acct_ids, use_published=False
        )
        for aid in acct_ids:
            assert narrow.day(aid, d_target) == wide.day(aid, d_target)

        # Mark Roth's snapshot as origin='manual' -> never observed_certified.
        roth_snap = (
            session.query(HoldingSnapshot).filter_by(account_id=accts["roth"].account_id).one()
        )
        roth_snap.origin = "manual"
        session.commit()
        clear_all_revision_caches()

        ledger = build_account_ledger(
            session, _FRESH, _FRESH, account_ids=acct_ids, use_published=False
        )
        assert (
            ledger.day(accts["roth"].account_id, _FRESH).observation_key
            == "manual_holdings_snapshot"
        )

        perf = compute_performance_series(
            session, _FRESH - timedelta(days=30), _FRESH, Decimal(0), False
        )
        assert perf.reconstruction_certification != "observed_certified"
        assert perf.reconstruction_certification == "modeled_provisional"
    finally:
        session.close()


def test_current_book_invariants_and_strict_canonical_identity() -> None:
    clear_all_revision_caches()
    session = _make_session()
    try:
        _seed_parity_book(session)
        # Add two securities sharing a bare ticker 'SAME' with NO CUSIP/ISIN/OCC:
        # sync_canonical_identities MUST NOT merge them.
        s1 = Security(plaid_security_id="bare-1", ticker="SAME", name="Issuer One", type="cs")
        s2 = Security(plaid_security_id="bare-2", ticker="SAME", name="Issuer Two", type="cs")
        # Add two OCC option securities across providers with matching option contract:
        # sync_canonical_identities MUST merge them into one Instrument.
        opt1 = Security(
            plaid_security_id="opt-1",
            ticker="AAPL  260821C00200000",
            name="AAPL Call",
            type="opt",
        )
        opt2 = Security(
            plaid_security_id="opt-2",
            ticker="AAPL  260821C00200000",
            name="AAPL Call (Snap)",
            type="opt",
        )
        session.add_all([s1, s2, opt1, opt2])
        session.commit()

        sync_canonical_identities(session)
        session.commit()

        # Matching CUSIP securities share one instrument_id; bare tickers stay distinct;
        # matching OCC options share one instrument_id.
        sec_a = session.query(Security).filter_by(plaid_security_id="par-sa").one()
        sec_a_snap = session.query(Security).filter_by(plaid_security_id="par-sa-snap").one()
        assert sec_a.instrument_id is not None
        assert sec_a.instrument_id == sec_a_snap.instrument_id
        assert s1.instrument_id is not None and s2.instrument_id is not None
        assert s1.instrument_id != s2.instrument_id
        assert opt1.instrument_id is not None
        assert opt1.instrument_id == opt2.instrument_id

        book = build_current_book(session, market_day=_FRESH)
        assert book.status == "available"
        assert book.total_value is not None
        assert book.cash_value == Decimal("250.00")
        assert book.equity_value is not None
        assert sum(book.by_tax_treatment.values(), Decimal(0)) == book.total_value
        assert book.equity_value + book.cash_value == book.total_value
        assert (
            sum(
                (a.value for a in book.accounts if a.included_in_totals and a.value is not None),
                Decimal(0),
            )
            == book.total_value
        )
        # CUSIP-matched AAAA positions consolidated across Roth + Brokerage into one position
        aaaa_positions = [p for p in book.positions if p.ticker == "AAAA"]
        assert len(aaaa_positions) == 1
        assert aaaa_positions[0].instrument_id == sec_a.instrument_id
        assert len(aaaa_positions[0].account_ids) == 2
    finally:
        session.close()


def test_revision_bundle_sync_runs_detail_summary_and_degraded_health() -> None:
    clear_all_revision_caches()
    session = _make_session()
    try:
        _seed_parity_book(session)
        run = RefreshRun(
            run_id="run-test-1",
            trigger_source="cli_daily_refresh",
            status="succeeded",
            published_revision="rev-1234567890abcdef",
            started_at=_SYNC_AT,
            finished_at=_SYNC_AT,
            summary_json='{"failures":0}',
        )
        session.add(run)
        session.flush()
        session.add(
            RefreshRunStep(
                run_id="run-test-1",
                step_name="plaid_snapshot",
                status="ok",
                rows_written=3,
                started_at=_SYNC_AT,
                finished_at=_SYNC_AT,
            )
        )
        session.commit()

        app = create_app()
        app.dependency_overrides[get_session] = lambda: (yield session)
        client = TestClient(app)

        rev_resp = client.get("/api/v1/revision")
        assert rev_resp.status_code == 200
        rev_data = rev_resp.json()
        assert rev_data["revision"].startswith("rev-")
        assert rev_data["ledger_published"] is False

        bundle_default = client.get("/api/v1/bundle")
        assert bundle_default.status_code == 200
        b_data = bundle_default.json()
        assert b_data["included"] == ["revision", "portfolio-snapshot", "data-quality"]
        assert b_data["revision"] == rev_data["revision"]
        assert set(b_data["resources"]) == {"revision", "portfolio-snapshot", "data-quality"}

        bundle_bad = client.get("/api/v1/bundle", params={"include": "nonexistent"})
        assert bundle_bad.status_code == 400
        assert bundle_bad.json()["error"]["code"] == "INVALID_BUNDLE_INCLUDE"

        runs_resp = client.get("/api/v1/sync-runs")
        assert runs_resp.status_code == 200
        runs_data = runs_resp.json()
        assert any(
            r["run_id"] == "run-test-1" and r["steps"][0]["step_name"] == "plaid_snapshot"
            for r in runs_data["runs"]
        )

        full_perf = client.get(
            "/api/v1/analytics/performance",
            params={
                "start_date": (_FRESH - timedelta(days=90)).isoformat(),
                "end_date": _FRESH.isoformat(),
            },
        ).json()
        summary_perf = client.get(
            "/api/v1/analytics/performance",
            params={
                "start_date": (_FRESH - timedelta(days=90)).isoformat(),
                "end_date": _FRESH.isoformat(),
                "detail": "summary",
            },
        ).json()
        assert len(full_perf["series"]["points"]) > 2
        assert len(summary_perf["series"]["points"]) == 2
        assert (
            summary_perf["series"]["equation_receipt"]["calculation_id"]
            == full_perf["series"]["equation_receipt"]["calculation_id"]
        )

        # Degraded /api/v1/health when database session raises on execute.
        class _BrokenSession:
            def execute(self, *_args: object, **_kwargs: object) -> object:
                raise RuntimeError("db offline")

        bad_app = create_app()
        bad_app.dependency_overrides[get_session] = lambda: (yield _BrokenSession())
        bad_client = TestClient(bad_app)
        h_resp = bad_client.get("/api/v1/health")
        assert h_resp.status_code == 200
        h_data = h_resp.json()
        assert h_data["database_ok"] is False
        assert h_data["status"] == "degraded"
    finally:
        session.close()


def test_current_book_handles_28_digit_repeating_decimals_without_500() -> None:
    """Repeating 28-digit Decimal values across multiple tax buckets must quantize
    cleanly before summation and never trigger an AssertionError / 500."""
    from portfolio_tracker.services.account_ledger import AccountDay, AccountLedger
    from portfolio_tracker.services.owner_rulings import ZeroValueDateRules

    clear_all_revision_caches()
    session = _make_session()
    try:
        item = Item(source="plaid", plaid_item_id="i-28", institution_name="B", is_data_active=True)
        session.add(item)
        session.flush()
        a_roth = Account(
            item_id=item.item_id, plaid_account_id="a1", name="Roth", type="investment", subtype="roth ira"
        )
        a_hsa = Account(
            item_id=item.item_id, plaid_account_id="a2", name="HSA", type="investment", subtype="hsa"
        )
        a_tax = Account(
            item_id=item.item_id, plaid_account_id="a3", name="Taxable", type="brokerage", subtype="brokerage"
        )
        session.add_all([a_roth, a_hsa, a_tax])
        session.commit()

        # Construct repeating 28-digit values that are non-associative under raw Decimal(28)
        v1 = Decimal("1000000") + Decimal(1) / Decimal(3)
        v2 = Decimal("1000000") + Decimal(1) / Decimal(7)
        v3 = Decimal("1000000") + Decimal(1) / Decimal(11)
        c1 = Decimal(1) / Decimal(3)
        c2 = Decimal(1) / Decimal(7)
        c3 = Decimal(1) / Decimal(11)

        from unittest.mock import patch

        accts = frozenset({a_roth.account_id, a_hsa.account_id, a_tax.account_id})
        fake_ledger = AccountLedger(
            start_date=_FRESH,
            end_date=_FRESH,
            account_ids=accts,
            days={
                a_roth.account_id: {
                    _FRESH: AccountDay(a_roth.account_id, _FRESH, {}, {}, c1, v1, "snapshot", Decimal(0))
                },
                a_hsa.account_id: {
                    _FRESH: AccountDay(a_hsa.account_id, _FRESH, {}, {}, c2, v2, "snapshot", Decimal(0))
                },
                a_tax.account_id: {
                    _FRESH: AccountDay(a_tax.account_id, _FRESH, {}, {}, c3, v3, "snapshot", Decimal(0))
                },
            },
            opened_on={},
            is_option_key={},
            key_name={},
            key_security_ids={},
            inferred_drips=(),
            date_rules=ZeroValueDateRules({}, {}),
            first_own_snapshot={},
            last_own_snapshot={},
        )

        with patch("portfolio_tracker.services.current_book.build_account_ledger", return_value=fake_ledger):
            book = build_current_book(session, market_day=_FRESH)

        assert book.status == "available"
        assert book.total_value is not None
        assert book.cash_value is not None
        assert book.equity_value is not None
        assert sum(book.by_tax_treatment.values(), Decimal(0)) == book.total_value
        assert book.equity_value + book.cash_value == book.total_value
        assert (
            sum((a.value for a in book.accounts if a.included_in_totals and a.value is not None), Decimal(0))
            == book.total_value
        )
    finally:
        session.close()


def test_current_book_unlinked_canonical_account_id_never_collides_with_account_id() -> None:
    """An unlinked account must report canonical_account_id=None instead of falling back
    to account_id, which belongs to a separate autoincrement ID space."""
    from portfolio_tracker.models import CanonicalAccount

    clear_all_revision_caches()
    session = _make_session()
    try:
        accts = _seed_parity_book(session)
        roth = accts["roth"]
        brokerage = accts["brokerage"]
        # Create CanonicalAccount whose canonical_account_id equals roth.account_id,
        # and assign it ONLY to brokerage while leaving roth unlinked (None).
        canon = CanonicalAccount(
            canonical_account_id=roth.account_id,
            display_name="Brokerage Canonical",
            institution_name="Broker B",
            account_mask="9999",
        )
        session.add(canon)
        session.flush()
        brokerage.canonical_account_ref_id = canon.canonical_account_id
        roth.canonical_account_ref_id = None
        session.commit()

        book = build_current_book(session, market_day=_FRESH)
        by_aid = {a.account_id: a for a in book.accounts}
        assert by_aid[roth.account_id].canonical_account_id is None
        assert by_aid[brokerage.account_id].canonical_account_id == roth.account_id
    finally:
        session.close()


def test_published_ledger_refuses_corrupt_provenance_and_rejects_tampered_materialized_rows() -> None:
    """publish_ledger must refuse corrupt provenance digests, and load_published_ledger
    must verify integrity_receipt_sha256 + per-row ledger_account_days digests and
    fall back cleanly to live on tampering."""
    import pytest
    from sqlalchemy import text

    from portfolio_tracker.models import (
        CashFlowReconciliationDecision,
        CashFlowSourceEvent,
        LedgerAccountDay,
        LedgerPublication,
        PublishedExternalFlow,
    )
    from portfolio_tracker.services.ledger_publication import ProvenanceIntegrityError

    clear_all_revision_caches()
    session = _make_session()
    try:
        accts = _seed_parity_book(session)
        acct_ids = frozenset(a.account_id for a in accts.values())
        win_start = _FRESH - timedelta(days=30)

        # 1. Valid publish succeeds and loads from materialized rows
        publish_ledger(session, start_date=win_start, end_date=_FRESH)
        session.commit()
        rev = get_portfolio_revision(session)
        loaded_ok = load_published_ledger(
            session,
            start_date=win_start,
            end_date=_FRESH,
            account_ids=acct_ids,
            expected_input_fingerprint=rev.input_fingerprint_sha256,
        )
        assert loaded_ok is not None
        true_val = loaded_ok.day(accts["roth"].account_id, _FRESH).value

        # 2. Tamper directly with a materialized ledger_account_days row -> loader rejects
        #    and build_account_ledger falls back to the true live value.
        session.execute(
            text(
                "UPDATE ledger_account_days SET value_micros = 999999999000000 "
                "WHERE account_id = :aid AND market_day = :mday"
            ),
            {"aid": accts["roth"].account_id, "mday": _FRESH.isoformat()},
        )
        session.commit()
        clear_all_revision_caches()
        assert (
            load_published_ledger(
                session,
                start_date=win_start,
                end_date=_FRESH,
                account_ids=acct_ids,
                expected_input_fingerprint=rev.input_fingerprint_sha256,
            )
            is None
        )
        fallback = build_account_ledger(
            session, _FRESH, _FRESH, account_ids=acct_ids, use_published=True
        )
        assert fallback.day(accts["roth"].account_id, _FRESH).value == true_val

        # 2b. Republish clean, then tamper directly with a published_external_flows row
        #     -> loader detects flow digest mismatch and falls back to live cleanly.
        publish_ledger(session, start_date=win_start, end_date=_FRESH)
        session.commit()
        clear_all_revision_caches()
        assert session.query(PublishedExternalFlow).count() >= 1
        assert (
            load_published_ledger(
                session,
                start_date=win_start,
                end_date=_FRESH,
                account_ids=acct_ids,
                expected_input_fingerprint=rev.input_fingerprint_sha256,
            )
            is not None
        )
        session.execute(
            text("UPDATE published_external_flows SET signed_amount_micros = 999999999000000")
        )
        session.commit()
        clear_all_revision_caches()
        assert (
            load_published_ledger(
                session,
                start_date=win_start,
                end_date=_FRESH,
                account_ids=acct_ids,
                expected_input_fingerprint=rev.input_fingerprint_sha256,
            )
            is None
        )
        flow_fallback = build_account_ledger(
            session, _FRESH, _FRESH, account_ids=acct_ids, use_published=True
        )
        assert flow_fallback.day(accts["roth"].account_id, _FRESH).value == true_val

        # 3. Republish clean, then tamper with LedgerPublication.metadata_json -> loader rejects
        publish_ledger(session, start_date=win_start, end_date=_FRESH)
        session.commit()
        pub_row = session.get(LedgerPublication, 1)
        assert pub_row is not None
        pub_row.metadata_json = (
            pub_row.metadata_json.replace("true", "false", 1)
            if "true" in pub_row.metadata_json
            else pub_row.metadata_json + " "
        )
        session.commit()
        assert (
            load_published_ledger(
                session,
                start_date=win_start,
                end_date=_FRESH,
                account_ids=acct_ids,
                expected_input_fingerprint=rev.input_fingerprint_sha256,
            )
            is None
        )

        # Republish clean so we can assert pre/post publication state is preserved on refusal.
        publish_ledger(session, start_date=win_start, end_date=_FRESH)
        session.commit()
        pre_day_count = session.query(LedgerAccountDay).count()
        assert pre_day_count > 0
        pre_pub = session.get(LedgerPublication, 1)
        assert pre_pub is not None
        pre_pub_rev = pre_pub.publication_revision

        # 4. Corrupt attestation digest -> publish_ledger refuses with ProvenanceIntegrityError
        #    without modifying existing LedgerAccountDay rows or LedgerPublication.
        att = session.query(CashFlowSourceAttestation).first()
        assert att is not None
        orig_sha = att.source_event_set_sha256
        att.source_event_set_sha256 = "f" * 64
        session.commit()
        with pytest.raises(ProvenanceIntegrityError, match="attestations_invalid=1"):
            publish_ledger(session, start_date=win_start, end_date=_FRESH)
        assert session.query(LedgerAccountDay).count() == pre_day_count
        pub_after_att = session.get(LedgerPublication, 1)
        assert pub_after_att is not None
        assert pub_after_att.publication_revision == pre_pub_rev
        att.source_event_set_sha256 = orig_sha
        session.commit()

        # 5. Corrupt decision payload digest -> publish_ledger refuses with ProvenanceIntegrityError
        #    without modifying existing LedgerAccountDay rows or LedgerPublication.
        ev = CashFlowSourceEvent(
            source_event_id="e" * 64,
            attestation_id=att.attestation_id,
            source_record_id="rec-tamper",
            source_locator_kind="provider_record",
            source_locator="rec-tamper",
            source_row_sha256="d" * 64,
            activity_date=_FRESH,
            source_amount=Decimal("10"),
            source_amount_sign_basis="provider_reported",
            currency="USD",
        )
        session.add(ev)
        session.flush()
        att.source_event_set_sha256 = canonical_source_event_set_sha256((ev,))
        dec = CashFlowReconciliationDecision(
            decision_key="c" * 64,
            source_event_id=ev.source_event_id,
            target_transaction_id=None,
            resolution_kind="internal",
            classification="internal",
            signed_external_amount=Decimal("0"),
            effective_date=_FRESH,
            effective_date_basis="source_activity",
            effective_timezone="UTC",
            decision_authority="provider",
            confidence="exact",
            assumption_code=None,
            methodology_version="1",
            decision_payload_sha256="b" * 64,
            approved_at=_SYNC_AT,
        )
        session.add(dec)
        session.commit()
        with pytest.raises(ProvenanceIntegrityError, match="decisions_invalid=1"):
            publish_ledger(session, start_date=win_start, end_date=_FRESH)
        assert session.query(LedgerAccountDay).count() == pre_day_count
        pub_after_dec = session.get(LedgerPublication, 1)
        assert pub_after_dec is not None
        assert pub_after_dec.publication_revision == pre_pub_rev
    finally:
        session.close()


def test_canonical_link_reactivation_records_value_free_operation_run_audit() -> None:
    """Reactivating a closed AccountProviderLink writes a value-free OperationRun receipt
    both when reusing the original CanonicalAccount and when reallocating on collision."""
    import json

    from portfolio_tracker.models import AccountProviderLink, OperationRun

    clear_all_revision_caches()
    session = _make_session()
    try:
        item1 = Item(
            source="plaid",
            plaid_item_id="react-item-1",
            institution_name="Broker R",
            is_data_active=True,
            last_refreshed_at=_SYNC_AT,
        )
        session.add(item1)
        session.flush()
        acct1 = Account(
            item_id=item1.item_id,
            plaid_account_id="react-acct-1",
            name="Broker R Brokerage",
            mask="4242",
            type="investment",
            subtype="brokerage",
        )
        session.add(acct1)
        session.commit()

        # Initial link creation produces zero reactivation audit rows.
        sync_canonical_identities(session)
        session.commit()
        orig_ca_id = acct1.canonical_account_ref_id
        assert orig_ca_id is not None
        assert (
            session.query(OperationRun).filter_by(operation="canonical_link_reactivated").count()
            == 0
        )

        # Deactivate item -> closes link, still zero reactivation audit rows.
        item1.is_data_active = False
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        link1 = session.query(AccountProviderLink).filter_by(account_id=acct1.account_id).one()
        assert link1.valid_to is not None
        assert link1.closed_reason == "item_inactive"
        assert (
            session.query(OperationRun).filter_by(operation="canonical_link_reactivated").count()
            == 0
        )

        # Case 1: Reactivate item1 cleanly -> reuses orig_ca_id and logs OperationRun receipt.
        item1.is_data_active = True
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        session.refresh(link1)
        assert link1.valid_to is None
        assert link1.canonical_account_id == orig_ca_id

        runs_after_reuse = (
            session.query(OperationRun)
            .filter_by(operation="canonical_link_reactivated")
            .order_by(OperationRun.requested_at)
            .all()
        )
        assert len(runs_after_reuse) == 1
        assert runs_after_reuse[0].status == "succeeded"
        assert runs_after_reuse[0].receipt_json is not None
        rec1 = json.loads(runs_after_reuse[0].receipt_json)
        assert rec1["account_id"] == acct1.account_id
        assert rec1["canonical_account_id"] == orig_ca_id
        assert rec1["prior_canonical_account_id"] == orig_ca_id
        assert rec1["prior_closed_reason"] == "item_inactive"
        assert rec1["provider"] == "plaid"
        assert rec1["reallocated"] is False
        assert rec1["prior_ended_at"]
        assert rec1["reactivated_at"]
        assert "react-acct-1" not in runs_after_reuse[0].receipt_json

        # Case 2: Deactivate item1, relink another active account claiming orig_ca_id,
        # then reactivate item1 -> allocates a new CanonicalAccount and logs reallocated=True.
        item1.is_data_active = False
        session.commit()
        sync_canonical_identities(session)
        session.commit()

        item2 = Item(
            source="plaid",
            plaid_item_id="react-item-2",
            institution_name="Broker R",
            is_data_active=True,
            last_refreshed_at=_SYNC_AT,
        )
        session.add(item2)
        session.flush()
        acct2 = Account(
            item_id=item2.item_id,
            plaid_account_id="react-acct-2",
            name="Broker R Brokerage Relinked",
            mask="4242",
            type="investment",
            subtype="brokerage",
        )
        session.add(acct2)
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        assert acct2.canonical_account_ref_id == orig_ca_id

        item1.is_data_active = True
        session.commit()
        sync_canonical_identities(session)
        session.commit()
        session.refresh(link1)
        assert link1.valid_to is None
        assert link1.canonical_account_id != orig_ca_id

        runs_after_realloc = (
            session.query(OperationRun)
            .filter_by(operation="canonical_link_reactivated")
            .order_by(OperationRun.requested_at)
            .all()
        )
        assert len(runs_after_realloc) == 2
        realloc_receipts = [
            json.loads(r.receipt_json) for r in runs_after_realloc if r.receipt_json is not None
        ]
        reallocated_rows = [r for r in realloc_receipts if r["reallocated"] is True]
        assert len(reallocated_rows) == 1
        assert reallocated_rows[0]["prior_canonical_account_id"] == orig_ca_id
        assert reallocated_rows[0]["canonical_account_id"] == link1.canonical_account_id

        # Verify /api/v1/sync-runs surfaces the audit operation cleanly.
        app = create_app()
        app.dependency_overrides[get_session] = lambda: (yield session)
        client = TestClient(app)
        sr_resp = client.get("/api/v1/sync-runs")
        assert sr_resp.status_code == 200
        assert any(
            r["kind"] == "operation" and r["name"] == "canonical_link_reactivated"
            for r in sr_resp.json()["runs"]
        )
    finally:
        session.close()
