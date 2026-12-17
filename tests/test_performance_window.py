"""Default and explicit boundary behavior for performance API windows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import (
    holding,
    label_carrying,
    morning_capture,
    transaction,
    yfinance_split_adjusted_price,
)

from portfolio_tracker.models import (
    Account,
    AccountValuationObservation,
    AccountValuationSourceKind,
    Benchmark,
    CashFlowSourceAttestation,
    Item,
    Security,
)
from portfolio_tracker.services.account_valuations import (
    NewAccountValuationObservation,
    account_valuation_observation_key,
)
from portfolio_tracker.services.cashflow_source_coverage import (
    canonical_source_event_set_sha256,
)
from portfolio_tracker.services.account_ledger import (
    assess_portfolio_window,
    build_account_ledger,
)
from portfolio_tracker.services.performance import (
    benchmark_source_date,
    performance_account_ids,
    resolve_performance_window,
)


def _seed_snapshot_account(session, *, account_key: str) -> Account:
    item = Item(
        source="plaid",
        plaid_item_id=f"item-{account_key}",
        institution_name="Broker",
        is_data_active=True,
    )
    account = Account(
        item=item,
        plaid_account_id=f"account-{account_key}",
        name=account_key,
        type="investment",
    )
    session.add(account)
    session.flush()
    return account


def _valuation_row(
    *,
    account_id: int,
    as_of_date: date,
    total_value: Decimal,
    source_provider: str,
    source_reference: str,
    source_record_id: str,
    fetched_at: datetime,
    is_complete: bool = True,
    as_of_at: datetime | None = None,
) -> AccountValuationObservation:
    value = NewAccountValuationObservation(
        account_id=account_id,
        as_of_date=as_of_date,
        total_value=total_value,
        cash_value=Decimal(0),
        currency="USD",
        source_kind=AccountValuationSourceKind.PROVIDER_API,
        source_provider=source_provider,
        source_reference=source_reference,
        source_record_id=source_record_id,
        source_payload_sha256=None,
        fetched_at=fetched_at,
        is_complete=is_complete,
        is_empty=False,
        as_of_at=as_of_at,
    )
    return AccountValuationObservation(
        observation_key=account_valuation_observation_key(value),
        account_id=value.account_id,
        as_of_date=value.as_of_date,
        total_value=value.total_value,
        cash_value=value.cash_value,
        currency=value.currency,
        source_kind=value.source_kind.value,
        source_provider=value.source_provider,
        source_reference=value.source_reference,
        source_record_id=value.source_record_id,
        source_payload_sha256=value.source_payload_sha256,
        normalization_version="1",
        fetched_at=value.fetched_at,
        is_complete=value.is_complete,
        is_empty=value.is_empty,
        as_of_at=value.as_of_at,
    )


def test_omitted_end_uses_latest_complete_portfolio_observation(session) -> None:
    complete_date = date(2026, 8, 28)
    partial_later_date = date(2026, 9, 1)
    security = Security(plaid_security_id="window-security", ticker="WINDOW", type="cs")
    session.add(security)
    session.flush()
    first = _seed_snapshot_account(session, account_key="first")
    second = _seed_snapshot_account(session, account_key="second")
    session.add_all(
        [
            holding(account, security, label_carrying(complete_date), 1, institution_value=100)
            for account in (first, second)
        ]
        + [holding(first, security, label_carrying(partial_later_date), 1, institution_value=101)]
    )
    session.commit()

    start, end = resolve_performance_window(session, None, None, include_backfill=False)

    assert end == complete_date
    assert start == complete_date


def _seed_valuation(session, account: Account, *, as_of_date: date) -> None:
    session.add(
        _valuation_row(
            account_id=account.account_id,
            as_of_date=as_of_date,
            total_value=Decimal(100),
            source_provider="plaid",
            source_reference="investments/holdings/get.accounts[].balances",
            source_record_id=f"record-{account.account_id}-{as_of_date}",
            fetched_at=morning_capture(as_of_date),
        )
    )


def _seed_flow_attestation(session, account: Account, *, end: date) -> None:
    session.add(
        CashFlowSourceAttestation(
            attestation_key=f"attestation-{account.account_id}",
            account_id=account.account_id,
            coverage_start=date(2026, 1, 1),
            coverage_end=end,
            source_type="brokerage_statement",
            source_reference="synthetic:coverage",
            source_sha256="a" * 64,
            captured_at=datetime(2026, 10, 20, tzinfo=UTC),
            approved_at=datetime(2026, 10, 20, tzinfo=UTC),
            methodology_version="1",
            account_identity_sha256="a" * 64,
            account_mapping_basis="owner_confirmed",
            account_mapping_confidence="exact",
            source_format="synthetic",
            parser_version="test-v1",
            source_timezone="UTC",
            source_row_count=0,
            cashflow_candidate_count=0,
            source_event_set_sha256=canonical_source_event_set_sha256(()),
            manifest_sha256="f" * 64,
        )
    )


def _seed_bank_account(session, *, subtype: str = "CHECKING") -> Account:
    account = _seed_snapshot_account(session, account_key=f"bank-{subtype}")
    account.subtype = subtype
    return account


def test_bank_account_without_activity_does_not_block_a_complete_observation(session) -> None:
    observed = date(2026, 10, 6)
    broker = _seed_snapshot_account(session, account_key="broker")
    bank = _seed_bank_account(session)
    _seed_valuation(session, broker, as_of_date=observed)
    session.commit()

    assert bank.account_id not in performance_account_ids(session, date.min, date.max)
    assert resolve_performance_window(session, None, None, include_backfill=False) == (
        observed,
        observed,
    )


def test_bank_account_with_in_window_activity_stays_in_the_universe(session) -> None:
    bank = _seed_bank_account(session)
    session.add(
        transaction(
            "bank-activity",
            bank,
            date(2026, 10, 6),
            "cash",
            quantity=0,
            amount=10,
            name="Activity",
            price=0,
            subtype="deposit",
            currency="USD",
        )
    )
    session.commit()

    assert bank.account_id in performance_account_ids(
        session, date(2026, 10, 1), date(2026, 10, 31)
    )
    assert bank.account_id not in performance_account_ids(
        session, date(2026, 11, 1), date(2026, 11, 30)
    )


def test_investment_account_without_a_subtype_still_blocks_completeness(session) -> None:
    observed = date(2026, 10, 6)
    reported = _seed_snapshot_account(session, account_key="reported")
    silent = _seed_snapshot_account(session, account_key="silent")
    _seed_valuation(session, reported, as_of_date=observed)
    session.commit()

    assert silent.account_id in performance_account_ids(session, date.min, date.max)
    assert observed not in assess_portfolio_window(session, observed, observed).daily_values


def test_omitted_end_steps_back_to_the_last_flow_covered_observation(session) -> None:
    account = _seed_snapshot_account(session, account_key="lagging-flows")
    days = [date(2026, 10, 6), date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)]
    for day in days:
        _seed_valuation(session, account, as_of_date=day)
    _seed_flow_attestation(session, account, end=date(2026, 11, 2))
    session.commit()

    # Flow coverage attestations are informational metadata and no longer shorten the window.
    assert resolve_performance_window(session, None, None, include_backfill=False) == (
        date(2026, 10, 6),
        date(2026, 11, 3),
    )


def test_explicit_end_is_not_moved_by_flow_coverage(session) -> None:
    account = _seed_snapshot_account(session, account_key="explicit-end")
    for day in (date(2026, 10, 6), date(2026, 11, 3)):
        _seed_valuation(session, account, as_of_date=day)
    _seed_flow_attestation(session, account, end=date(2026, 11, 2))
    session.commit()

    assert resolve_performance_window(
        session, date(2026, 10, 6), date(2026, 11, 3), include_backfill=False
    ) == (date(2026, 10, 6), date(2026, 11, 3))


def test_old_flow_shortfall_keeps_the_latest_observation_visible(session) -> None:
    account = _seed_snapshot_account(session, account_key="old-shortfall")
    latest = date(2026, 11, 3)
    for day in (date(2026, 10, 6), latest - timedelta(days=1), latest):
        _seed_valuation(session, account, as_of_date=day)
    _seed_flow_attestation(session, account, end=date(2026, 9, 3))
    session.commit()

    assert resolve_performance_window(session, None, None, include_backfill=False)[1] == latest


def test_single_observation_returns_unavailable_instead_of_crashing(client, session) -> None:
    observed = date(2026, 8, 28)
    security = Security(plaid_security_id="single-window-security", ticker="ONE", type="cs")
    account = _seed_snapshot_account(session, account_key="single-window")
    session.add(security)
    session.flush()
    session.add(holding(account, security, label_carrying(observed), 1, institution_value=100))
    session.commit()

    response = client.get("/api/v1/analytics/performance")

    assert response.status_code == 200
    payload = response.json()["series"]
    assert payload["calculation_status"] == "unavailable"
    assert "performance_window_too_short" in payload["calculation_reason_codes"]


def test_include_backfill_preserves_two_year_transaction_walkback_default(session) -> None:
    observed = date(2026, 8, 28)
    transaction_date = observed - timedelta(days=900)
    security = Security(plaid_security_id="backfill-window-security", ticker="BACK", type="cs")
    account = _seed_snapshot_account(session, account_key="backfill-window")
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(observed), 1, institution_value=100),
            transaction(
                "backfill-window-transaction",
                account,
                transaction_date,
                "buy",
                quantity=1,
                amount=50,
                name="Buy",
                currency="USD",
            ),
        ]
    )
    session.commit()

    start, end = resolve_performance_window(session, None, None, include_backfill=True)

    assert end == observed
    assert start == observed - timedelta(days=730)


def test_omitted_window_selects_one_matched_observation_basis(session) -> None:
    snapshot_start = date(2026, 7, 1)
    snapshot_end = date(2026, 8, 31)
    total_date = date(2026, 9, 1)
    security = Security(plaid_security_id="matched-window-security", ticker="MATCH", type="cs")
    account = _seed_snapshot_account(session, account_key="matched-window")
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(as_of), 1, institution_value=value)
            for as_of, value in (
                (snapshot_start, Decimal(100)),
                (snapshot_end, Decimal(110)),
            )
        ]
        + [
            AccountValuationObservation(
                observation_key="d" * 64,
                account_id=account.account_id,
                as_of_date=total_date,
                total_value=Decimal(111),
                cash_value=Decimal(1),
                currency="USD",
                source_kind="provider_api",
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="matched-window",
                fetched_at=morning_capture(total_date),
                is_complete=True,
                is_empty=False,
            )
        ]
    )
    session.commit()

    start, end = resolve_performance_window(session, None, None, include_backfill=False)

    assert (start, end) == (snapshot_start, snapshot_end)


def test_modeled_explicit_start_uses_latest_holdings_end_not_newer_total(session) -> None:
    modeled_start = date(2024, 9, 3)
    snapshot_end = date(2026, 8, 31)
    total_date = date(2026, 9, 1)
    security = Security(plaid_security_id="modeled-end-security", ticker="MODEL", type="cs")
    account = _seed_snapshot_account(session, account_key="modeled-end")
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(snapshot_end), 1, institution_value=110),
            AccountValuationObservation(
                observation_key="e" * 64,
                account_id=account.account_id,
                as_of_date=total_date,
                total_value=Decimal(111),
                cash_value=Decimal(1),
                currency="USD",
                source_kind="provider_api",
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="modeled-end",
                fetched_at=morning_capture(total_date),
                is_complete=True,
                is_empty=False,
            ),
        ]
    )
    session.commit()

    start, end = resolve_performance_window(session, modeled_start, None, include_backfill=False)

    assert (start, end) == (modeled_start, snapshot_end)


def test_performance_end_remains_exact_when_caller_supplies_it(client, session) -> None:
    observed = date(2026, 8, 28)
    requested_end = date(2026, 9, 2)
    requested_start = date(2026, 8, 1)
    security = Security(plaid_security_id="explicit-security", ticker="EXACT", type="cs")
    session.add(security)
    session.flush()
    account = _seed_snapshot_account(session, account_key="explicit")
    session.add(holding(account, security, label_carrying(observed), 1, institution_value=100))
    session.commit()

    params = {
        "start_date": requested_start.isoformat(),
        "end_date": requested_end.isoformat(),
    }
    versioned = client.get("/api/v1/analytics/performance", params=params)

    assert versioned.status_code == 200
    assert versioned.json()["series"]["end_date"] == requested_end.isoformat()


def test_v1_default_performance_window_ends_at_latest_observation(client, session) -> None:
    observed = date(2026, 8, 28)
    security = Security(plaid_security_id="parity-security", ticker="PARITY", type="cs")
    session.add(security)
    session.flush()
    account = _seed_snapshot_account(session, account_key="parity")
    session.add(holding(account, security, label_carrying(observed), 1, institution_value=100))
    session.commit()

    versioned = client.get("/api/v1/analytics/performance")

    assert versioned.status_code == 200
    assert versioned.json()["series"]["end_date"] == observed.isoformat()


@pytest.mark.parametrize(
    ("capture_date_basis", "expected_certification", "expected_reason_codes"),
    [
        (False, "observed_certified", []),
        (
            True,
            "source_provisional",
            ["provider_valuation_as_of_unasserted"],
        ),
    ],
)
def test_complete_account_totals_supply_boundaries_and_receipt_keys(
    client,
    session,
    capture_date_basis: bool,
    expected_certification: str,
    expected_reason_codes: list[str],
) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    item = Item(
        source="snaptrade",
        plaid_item_id="account-total-item",
        institution_name="Broker",
        is_data_active=True,
    )
    account = Account(
        item=item,
        plaid_account_id="account-total-account",
        name="Explicitly empty-capable account",
        type="investment",
    )
    session.add(account)
    session.flush()
    opening = _valuation_row(
        account_id=account.account_id,
        as_of_date=start,
        total_value=Decimal(1000),
        source_provider="snaptrade",
        source_reference=(
            "account.balance.total;cached_as_fetched_no_provider_as_of"
            if capture_date_basis
            else "account.balance.total"
        ),
        source_record_id=f"balance-{start.isoformat()}",
        fetched_at=morning_capture(start),
        as_of_at=None if capture_date_basis else datetime(2026, 8, 3, 20, tzinfo=UTC),
    )
    closing = _valuation_row(
        account_id=account.account_id,
        as_of_date=end,
        total_value=Decimal(1100),
        source_provider="snaptrade",
        source_reference=(
            "account.balance.total;cached_as_fetched_no_provider_as_of"
            if capture_date_basis
            else "account.balance.total"
        ),
        source_record_id=f"balance-{end.isoformat()}",
        fetched_at=morning_capture(end),
        as_of_at=None if capture_date_basis else datetime(2026, 8, 28, 20, tzinfo=UTC),
    )
    session.add_all([opening, closing])
    session.add(
        CashFlowSourceAttestation(
            attestation_key="account-total-performance-window",
            account_id=account.account_id,
            coverage_start=start + timedelta(days=1),
            coverage_end=end,
            source_type="provider_export",
            source_reference="synthetic:account-total-window",
            source_sha256="c" * 64,
            captured_at=datetime(2026, 8, 29, tzinfo=UTC),
            approved_at=datetime(2026, 8, 29, tzinfo=UTC),
            methodology_version="1",
            account_identity_sha256="d" * 64,
            account_mapping_basis="owner_confirmed",
            account_mapping_confidence="exact",
            source_format="synthetic",
            parser_version="test-v1",
            source_timezone="UTC",
            source_row_count=0,
            cashflow_candidate_count=0,
            source_event_set_sha256=canonical_source_event_set_sha256(()),
            manifest_sha256="e" * 64,
            broker_archive_coverage="provider_asserted",
        )
    )
    session.add_all(
        [
            Benchmark(
                symbol=ticker,
                date=day,
                close=Decimal(100) if day <= start else Decimal(110),
                total_return_close=Decimal(100) if day <= start else Decimal(110),
            )
            for ticker in ("SPY", "QQQ")
            for offset in range((end - start).days + 1)
            if (day := start + timedelta(days=offset)).weekday() < 5
        ]
    )
    session.commit()

    resolved_start, resolved_end = resolve_performance_window(
        session, start, None, include_backfill=False
    )
    assert (resolved_start, resolved_end) == (start, end)

    params = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    versioned = client.get("/api/v1/analytics/performance", params=params)

    assert versioned.status_code == 200
    payload = versioned.json()["series"]
    assert payload["base_value"] == "1000.000000"
    assert payload["calculation_status"] == "available"
    assert payload["reconstruction_certification"] == expected_certification
    assert payload["calculation_reason_codes"] == expected_reason_codes
    assert payload["opening_value_provenance"] == "observed_account_valuation"
    assert payload["ending_value_provenance"] == "observed_account_valuation"
    assert payload["opening_valuation_observation_keys"] == [opening.observation_key]
    assert payload["ending_valuation_observation_keys"] == [closing.observation_key]
    assert payload["valuation_account_ids"] == [account.account_id]
    assert payload["equation_receipt"]["opening_valuation_observation_keys"] == [
        opening.observation_key
    ]
    assert payload["equation_receipt"]["ending_valuation_observation_keys"] == [
        closing.observation_key
    ]
    assert versioned.json()["meta"]["as_of"] == end.isoformat()
    assert versioned.json()["meta"]["account_coverage"]["included_account_ids"] == [
        account.account_id
    ]

    provenance = client.get(f"/api/v1/valuation-observations/{opening.observation_key}")
    assert provenance.status_code == 200
    provenance_payload = provenance.json()
    assert provenance_payload["source_provider"] == "snaptrade"
    assert provenance_payload["has_source_record_id"] is True
    assert "source_reference" not in provenance_payload
    assert "source_record_id" not in provenance_payload
    assert "total_value" not in provenance_payload


@pytest.mark.parametrize("lookback_days", [90, 180, 365, 730])
def test_first_class_lookback_horizons_have_legacy_v1_parity_and_exact_receipts(
    client,
    session,
    lookback_days: int,
) -> None:
    end = date(2026, 8, 28)
    start = end - timedelta(days=lookback_days)
    account = _seed_snapshot_account(session, account_key=f"horizon-{lookback_days}")
    opening = _valuation_row(
        account_id=account.account_id,
        as_of_date=start,
        total_value=Decimal(1000),
        source_provider="snaptrade",
        source_reference="account.balance.total",
        source_record_id=f"horizon-{lookback_days}-start",
        fetched_at=morning_capture(start),
        as_of_at=datetime(start.year, start.month, start.day, 20, tzinfo=UTC),
    )
    closing = _valuation_row(
        account_id=account.account_id,
        as_of_date=end,
        total_value=Decimal(1100),
        source_provider="snaptrade",
        source_reference="account.balance.total",
        source_record_id=f"horizon-{lookback_days}-end",
        fetched_at=morning_capture(end),
        as_of_at=datetime(end.year, end.month, end.day, 20, tzinfo=UTC),
    )
    session.add_all([opening, closing])
    session.add(
        CashFlowSourceAttestation(
            attestation_key=f"horizon-{lookback_days}-coverage",
            account_id=account.account_id,
            coverage_start=start + timedelta(days=1),
            coverage_end=end,
            source_type="provider_export",
            broker_archive_coverage="provider_asserted",
            source_reference=f"synthetic:horizon-{lookback_days}",
            source_sha256="a" * 64,
            captured_at=datetime(2026, 8, 29, tzinfo=UTC),
            approved_at=datetime(2026, 8, 29, tzinfo=UTC),
            methodology_version="1",
            account_identity_sha256="b" * 64,
            account_mapping_basis="owner_confirmed",
            account_mapping_confidence="exact",
            source_format="synthetic",
            parser_version="test-v1",
            source_timezone="UTC",
            source_row_count=0,
            cashflow_candidate_count=0,
            source_event_set_sha256=canonical_source_event_set_sha256(()),
            manifest_sha256="c" * 64,
        )
    )
    bench_lo = benchmark_source_date(start)
    session.add_all(
        Benchmark(
            symbol=symbol,
            date=day,
            close=Decimal(100) if day <= start else Decimal(110),
            total_return_close=Decimal(100) if day <= start else Decimal(110),
        )
        for symbol in ("SPY", "QQQ")
        for offset in range((end - bench_lo).days + 1)
        if (day := bench_lo + timedelta(days=offset)).weekday() < 5
    )
    session.commit()

    params = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    versioned = client.get("/api/v1/analytics/performance", params=params)

    assert versioned.status_code == 200
    payload = versioned.json()["series"]
    assert payload["calculation_status"] == "available"
    assert payload["reconstruction_certification"] == "observed_certified"
    assert payload["start_date"] == start.isoformat()
    assert payload["end_date"] == end.isoformat()
    assert payload["equation_receipt"]["requested_start_date"] == start.isoformat()
    assert payload["equation_receipt"]["requested_end_date"] == end.isoformat()


def test_tampered_account_valuation_is_rejected_by_calculation_and_receipt_api(
    client, session
) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    account = _seed_snapshot_account(session, account_key="tampered-total")
    opening = _valuation_row(
        account_id=account.account_id,
        as_of_date=start,
        total_value=Decimal(1000),
        source_provider="plaid",
        source_reference="accounts[].balances.current",
        source_record_id="tampered-total-start",
        fetched_at=morning_capture(start),
    )
    closing = _valuation_row(
        account_id=account.account_id,
        as_of_date=end,
        total_value=Decimal(1100),
        source_provider="plaid",
        source_reference="accounts[].balances.current",
        source_record_id="tampered-total-end",
        fetched_at=morning_capture(end),
    )
    session.add_all([opening, closing])
    session.commit()
    opening.total_value = Decimal(9999)
    session.commit()

    assessment = assess_portfolio_window(session, start, end)
    assert start not in assessment.daily_values
    assert end in assessment.daily_values
    assert assessment.within_budget is False

    provenance = client.get(f"/api/v1/valuation-observations/{opening.observation_key}")
    assert provenance.status_code == 409
    assert provenance.json()["detail"] == "valuation observation failed integrity validation"
    assert any("failed validation" in note for note in assessment.notes)


def test_partial_account_total_boundary_has_precise_unavailable_reason(client, session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    item = Item(
        source="snaptrade",
        plaid_item_id="partial-total-item",
        institution_name="Broker",
        is_data_active=True,
    )
    account = Account(
        item=item,
        plaid_account_id="partial-total-account",
        name="Partially observed account",
        type="investment",
    )
    session.add(account)
    session.flush()
    session.add_all(
        [
            AccountValuationObservation(
                observation_key="f" * 64,
                account_id=account.account_id,
                as_of_date=start,
                total_value=Decimal(1000),
                cash_value=Decimal(0),
                currency="USD",
                source_kind="provider_api",
                source_provider="snaptrade",
                source_reference="account.balance.total",
                source_record_id="complete-start",
                fetched_at=morning_capture(start),
                is_complete=True,
                is_empty=False,
            ),
            AccountValuationObservation(
                observation_key="9" * 64,
                account_id=account.account_id,
                as_of_date=end,
                total_value=Decimal(1100),
                cash_value=Decimal(0),
                currency="USD",
                source_kind="provider_api",
                source_provider="snaptrade",
                source_reference="account.balance.total",
                source_record_id="partial-end",
                fetched_at=morning_capture(end),
                is_complete=False,
                is_empty=False,
            ),
        ]
    )
    session.commit()

    response = client.get(
        "/api/v1/analytics/performance",
        params={"start_date": start.isoformat(), "end_date": end.isoformat()},
    )

    assert response.status_code == 200
    payload = response.json()["series"]
    assert payload["calculation_status"] == "unavailable"
    assert "error_budget_exceeded" in payload["calculation_reason_codes"]
    assert any(f"Account #{account.account_id}" in note for note in payload["notes"])


def test_newer_incomplete_observation_invalidates_same_day_complete_value(session) -> None:
    boundary = date(2026, 8, 28)
    account = _seed_snapshot_account(session, account_key="freshness-invalidates")
    session.add_all(
        [
            AccountValuationObservation(
                observation_key=key,
                account_id=account.account_id,
                as_of_date=boundary,
                total_value=value,
                cash_value=Decimal(0),
                currency="USD",
                source_kind="provider_api",
                source_provider="snaptrade",
                source_reference="account.balance.total",
                source_record_id="freshness-invalidates",
                fetched_at=fetched_at,
                is_complete=is_complete,
                is_empty=False,
            )
            for key, value, fetched_at, is_complete in (
                ("6" * 64, Decimal(1000), datetime(2026, 8, 28, 9, tzinfo=UTC), True),
                ("7" * 64, Decimal(1000), datetime(2026, 8, 28, 10, tzinfo=UTC), False),
            )
        ]
    )
    session.commit()

    ledger = build_account_ledger(session, boundary, boundary)
    acct_day = ledger.day(account.account_id, boundary)
    assert acct_day is not None
    assert acct_day.method != "snapshot" or acct_day.unbounded


def test_incomplete_account_total_does_not_poison_matched_holdings_boundaries(session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    account = _seed_snapshot_account(session, account_key="holdings-with-partial-total")
    security = Security(
        plaid_security_id="holdings-with-partial-total-security",
        ticker="HOLD",
        type="equity",
    )
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(as_of), 1, institution_value=value)
            for as_of, value in ((start, Decimal(100)), (end, Decimal(110)))
        ]
        + [
            _valuation_row(
                account_id=account.account_id,
                as_of_date=end,
                total_value=Decimal(110),
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="partial-optional-total",
                fetched_at=morning_capture(end),
                is_complete=False,
            )
        ]
    )
    session.commit()

    assessment = assess_portfolio_window(session, start, end)

    assert assessment.daily_provenance[start] == "observed_complete_snapshot"
    assert assessment.daily_provenance[end] == "observed_complete_snapshot"
    assert assessment.within_budget is True


def test_incomplete_current_total_does_not_poison_modeled_opening(session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    account = _seed_snapshot_account(session, account_key="modeled-with-partial-total")
    security = Security(
        plaid_security_id="modeled-with-partial-total-security",
        ticker="MODEL",
        type="equity",
    )
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(end), 1, institution_value=110),
            yfinance_split_adjusted_price(security, start, 100),
            _valuation_row(
                account_id=account.account_id,
                as_of_date=end,
                total_value=Decimal(110),
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="partial-current-total",
                fetched_at=morning_capture(end),
                is_complete=False,
            ),
        ]
    )
    session.commit()

    assessment = assess_portfolio_window(session, start, end)

    assert assessment.daily_provenance[start] == "modeled_transaction_walkback"
    assert assessment.daily_provenance[end] == "observed_complete_snapshot"
    assert assessment.daily_values[start] == Decimal(100)
    assert assessment.daily_values[end] == Decimal(110)


def test_active_investment_account_without_value_evidence_cannot_disappear(client, session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    observed = _seed_snapshot_account(session, account_key="observed-total")
    missing = _seed_snapshot_account(session, account_key="missing-total")
    session.add_all(
        [
            AccountValuationObservation(
                observation_key=key,
                account_id=observed.account_id,
                as_of_date=as_of,
                total_value=value,
                cash_value=Decimal(0),
                currency="USD",
                source_kind="provider_api",
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="observed-account",
                fetched_at=morning_capture(as_of),
                is_complete=True,
                is_empty=False,
            )
            for key, as_of, value in (
                ("1" * 64, start, Decimal(1000)),
                ("2" * 64, end, Decimal(1100)),
            )
        ]
        + [
            transaction(
                "missing-account-deposit",
                missing,
                start + timedelta(days=10),
                "cash",
                quantity=0,
                amount=-500,
                name="Deposit",
                subtype="deposit",
                currency="USD",
            )
        ]
    )
    session.commit()

    response = client.get(
        "/api/v1/analytics/performance",
        params={"start_date": start.isoformat(), "end_date": end.isoformat()},
    )

    assert response.status_code == 200
    payload = response.json()["series"]
    assert payload["calculation_status"] == "unavailable"
    assert payload["valuation_account_ids"] == sorted([observed.account_id, missing.account_id])
    assert "error_budget_exceeded" in payload["calculation_reason_codes"]
    assert [row["account_id"] for row in payload["source_coverage"]["accounts"]] == sorted(
        [observed.account_id, missing.account_id]
    )

    cash_flows = client.get(
        "/api/v1/cash-flows",
        params={"start_date": start.isoformat(), "end_date": end.isoformat()},
    ).json()
    assert cash_flows["is_complete"] is True
    assert cash_flows["source_coverage"]["is_complete"] is False
    assert [row["account_id"] for row in cash_flows["source_coverage"]["accounts"]] == sorted(
        [observed.account_id, missing.account_id]
    )


def test_account_total_on_only_one_boundary_keeps_matched_holdings_basis(client, session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    security = Security(plaid_security_id="basis-security", ticker="BASIS", type="cs")
    account = _seed_snapshot_account(session, account_key="basis-account")
    session.add(security)
    session.flush()
    session.add_all(
        [
            holding(account, security, label_carrying(as_of), 1, institution_value=value)
            for as_of, value in ((start, Decimal(900)), (end, Decimal(1100)))
        ]
        + [
            AccountValuationObservation(
                observation_key="3" * 64,
                account_id=account.account_id,
                as_of_date=start,
                total_value=Decimal(1000),
                cash_value=Decimal(100),
                currency="USD",
                source_kind="provider_api",
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="basis-account",
                fetched_at=morning_capture(start),
                is_complete=True,
                is_empty=False,
            )
        ]
    )
    session.commit()

    payload = client.get(
        "/api/v1/analytics/performance",
        params={"start_date": start.isoformat(), "end_date": end.isoformat()},
    ).json()["series"]

    assert payload["opening_value_provenance"] == "observed_complete_snapshot"
    assert payload["ending_value_provenance"] == "observed_complete_snapshot"
    assert payload["base_value"] == "900.000000"
    assert "account_valuation_boundary_basis_mismatch" not in payload["calculation_reason_codes"]


def test_account_total_only_book_rejects_index_exclusion(client, session) -> None:
    start = date(2026, 8, 3)
    end = date(2026, 8, 28)
    account = _seed_snapshot_account(session, account_key="total-only-index")
    session.add_all(
        [
            _valuation_row(
                account_id=account.account_id,
                as_of_date=as_of,
                total_value=value,
                source_provider="plaid",
                source_reference="accounts[].balances.current",
                source_record_id="total-only-index",
                fetched_at=morning_capture(as_of),
            )
            for as_of, value in ((start, Decimal(1000)), (end, Decimal(1100)))
        ]
    )
    session.commit()

    payload = client.get(
        "/api/v1/analytics/performance",
        params={
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "exclude_index_etfs": True,
        },
    ).json()["series"]

    assert payload["calculation_status"] == "unavailable"
    assert "error_budget_exceeded" in payload["calculation_reason_codes"]
    assert any("cannot exclude index ETFs" in note for note in payload["notes"])


def test_drawdown_and_risk_defaults_share_performance_observation_window(client, session) -> None:
    observed = date(2026, 8, 28)
    security = Security(plaid_security_id="risk-window-security", ticker="RISK", type="cs")
    account = _seed_snapshot_account(session, account_key="risk-window")
    session.add(security)
    session.flush()
    session.add(holding(account, security, label_carrying(observed), 1, institution_value=100))
    session.commit()

    combined = client.get("/api/v1/analytics/risk").json()
    drawdown = client.get("/api/v1/analytics/drawdown").json()

    assert drawdown["drawdown"]["start_date"] == observed.isoformat()
    assert drawdown["drawdown"]["end_date"] == observed.isoformat()
    assert combined["drawdown"]["start_date"] == observed.isoformat()
    assert combined["drawdown"]["end_date"] == observed.isoformat()
    assert drawdown["drawdown"] == combined["drawdown"]

    explicit_end = observed + timedelta(days=3)
    explicit = client.get(
        "/api/v1/analytics/drawdown",
        params={"start_date": observed.isoformat(), "end_date": explicit_end.isoformat()},
    ).json()
    assert explicit["drawdown"]["start_date"] == observed.isoformat()
    assert explicit["drawdown"]["end_date"] == explicit_end.isoformat()
