"""Cashflow direction inference (services/performance.py).

These are the rules the TWR / contributions pipeline depends on, classified by
NAME and subtype rather than the (inconsistent across brokers) amount sign.
"""

from __future__ import annotations

import pytest

from portfolio_tracker.services.external_flow_ledger import (
    classify_by_name,
    effective_classification,
)


class TestClassifyByName:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            pytest.param(
                "Dividend reinvestment purchase of 2 shares", "internal", id="reinvestment"
            ),
            # SoFi-via-Plaid mis-tags dividends as cash/withdrawal; the name saves us.
            pytest.param("cash - DIVIDEND USD", "internal", id="dividend"),
            pytest.param(
                "Completed outgoing margin balance transfer", "external_out", id="outgoing"
            ),
            pytest.param("ACH deposit from linked bank", "external_in", id="deposit"),
            # Owner ruling: promotional consideration is contributed capital, not
            # investment income—even when the broker calls it an interest payment.
            pytest.param(
                "ACAT In Bonus Interest Payment", "external_in", id="owner_approved_broker_bonus"
            ),
        ],
    )
    def test_name_hint(self, name, expected):
        assert classify_by_name(name) == expected

    def test_no_hint_returns_none(self):
        assert classify_by_name("Brokerage rebalance") is None

    def test_empty_name_returns_none(self):
        assert classify_by_name(None) is None
        assert classify_by_name("") is None


class TestEffectiveClassification:
    def test_override_short_circuits(self):
        # Override is returned verbatim, regardless of subtype.
        assert effective_classification("cash", "withdrawal", "internal") == "internal"
        assert effective_classification("cash", "deposit", "external_out") == "external_out"

    def test_name_hint_applies_to_transfer_rows(self):
        assert (
            effective_classification(
                "transfer", "transfer", None, name="Completed outgoing transfer"
            )
            == "external_out"
        )

    def test_name_hint_ignored_for_non_cashflow_types(self):
        # A SELL of a fund whose name contains "dividend" must NOT be reclassified.
        assert (
            effective_classification("sell", None, None, name="Vanguard Dividend Appreciation ETF")
            is None
        )

    def test_buy_and_sell_are_not_cashflow(self):
        assert effective_classification("buy", None, None) is None
        assert effective_classification("sell", None, None) is None

    def test_internal_transfer_subtype_is_internal(self):
        # Corporate-action subtypes move shares without external cash effect.
        assert effective_classification("transfer", "merger", None) == "internal"
        assert effective_classification("transfer", "split", None) == "internal"
