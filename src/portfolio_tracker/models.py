"""SQLAlchemy ORM models — the persisted shape of every domain object.

All financial quantities are `Numeric` (Decimal) to avoid float drift. Dates
are calendar dates (no time zone); timestamps that need wall-clock precision
are `DateTime(timezone=True)`.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from portfolio_tracker.sql_types import ExactDecimalText, MoneyMicros


class Base(DeclarativeBase):
    """Common base — all tables inherit timestamp behavior from here when needed."""


class ItemSource(StrEnum):
    """Which aggregator owns this Item's credentials and data path."""

    PLAID = "plaid"
    SNAPTRADE = "snaptrade"


class AccountType(StrEnum):
    """Plaid's `account.type` enum — top-level category."""

    INVESTMENT = "investment"
    DEPOSITORY = "depository"
    CREDIT = "credit"
    LOAN = "loan"
    BROKERAGE = "brokerage"
    OTHER = "other"


# Account types this app cares about. Plaid uses `investment` for retirement
# (IRA / 401k / 529 / HSA) and modern brokerage; `brokerage` is the legacy
# label some older institutions still return. Everything else is filtered out
# at ingest and via the `scrub` job.
INVESTMENT_ACCOUNT_TYPES: frozenset[str] = frozenset(
    {AccountType.INVESTMENT.value, AccountType.BROKERAGE.value}
)

# Provider-declared bank accounts can arrive under a brokerage login. An
# aggregator may still label them `investment`, so the subtype decides.
NON_INVESTMENT_ACCOUNT_SUBTYPES: frozenset[str] = frozenset({"checking", "savings"})


def is_non_investment_subtype(subtype: str | None) -> bool:
    return (subtype or "").strip().lower() in NON_INVESTMENT_ACCOUNT_SUBTYPES


class InvestmentTransactionType(StrEnum):
    """Plaid's `investment_transaction.type` enum."""

    BUY = "buy"
    SELL = "sell"
    CANCEL = "cancel"
    CASH = "cash"
    FEE = "fee"
    TRANSFER = "transfer"


class Item(Base):
    """One row per linked institution connection.

    `source` selects which aggregator owns the credentials and data path:
      * `plaid`     → uses `plaid_item_id` + `plaid_access_token_encrypted`
      * `snaptrade` → uses `snaptrade_user_id` + `snaptrade_user_secret_encrypted`
                       + `snaptrade_authorization_id`

    All credentials encrypted at rest via `crypto.encrypt_token`. Read back
    through `crypto.decrypt_token` — never log the decrypted value.
    """

    __tablename__ = "items"

    item_id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="plaid")

    # Plaid-specific (nullable — populated when source='plaid')
    plaid_item_id: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    plaid_access_token_encrypted: Mapped[str | None] = mapped_column(String, nullable=True)
    plaid_institution_id: Mapped[str | None] = mapped_column(String, nullable=True)

    # SnapTrade-specific (nullable — populated when source='snaptrade')
    snaptrade_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snaptrade_user_secret_encrypted: Mapped[str | None] = mapped_column(String, nullable=True)
    snaptrade_authorization_id: Mapped[str | None] = mapped_column(
        String, unique=True, nullable=True
    )

    institution_name: Mapped[str | None] = mapped_column(String, nullable=True)
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_transactions_cursor: Mapped[str | None] = mapped_column(String, nullable=True)

    # When False, every aggregation query (holdings, transactions, V series,
    # backfill, data quality, trade analysis) silently skips this item. The
    # connection itself stays linked and the snapshot job still touches it
    # so the access_token doesn't go stale — but the data it pulls doesn't
    # influence any user-facing number. Used to retire a redundant aggregator
    # connection (e.g., Plaid Robinhood when SnapTrade is now the source of
    # truth) without surrendering the Plaid Item slot.
    is_data_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )

    accounts: Mapped[list[Account]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


class Account(Base):
    """One row per account inside an Item (e.g., Roth IRA, Taxable, 401k)."""

    __tablename__ = "accounts"
    __table_args__ = (
        Index("ix_accounts_item_id", "item_id"),
        Index("ix_accounts_canonical_account_ref_id", "canonical_account_ref_id"),
    )

    account_id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.item_id", ondelete="CASCADE"), nullable=False
    )
    plaid_account_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    official_name: Mapped[str | None] = mapped_column(String, nullable=True)
    type: Mapped[str] = mapped_column(String, nullable=False)
    subtype: Mapped[str | None] = mapped_column(String, nullable=True)
    mask: Mapped[str | None] = mapped_column(String, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    canonical_account_ref_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, deferred=True
    )

    item: Mapped[Item] = relationship(back_populates="accounts")


class AccountValuationSourceKind(StrEnum):
    """Evidence channel that supplied a whole-account valuation."""

    PROVIDER_API = "provider_api"
    BROKERAGE_STATEMENT = "brokerage_statement"
    PROVIDER_EXPORT = "provider_export"


class AccountValuationObservation(Base):
    """Immutable broker-level total for one account and effective date.

    Unlike ``HoldingSnapshot``, this records the broker's whole-account total
    directly, including cash and explicit empty accounts.  ``observation_key``
    commits to the normalized value and its source identity; a corrected
    source value therefore appends a new row instead of rewriting evidence.
    """

    __tablename__ = "account_valuation_observations"
    __table_args__ = (
        CheckConstraint(
            "length(observation_key) = 64",
            name="ck_account_valuation_observations_key_length",
        ),
        CheckConstraint(
            "source_kind IN ('provider_api', 'brokerage_statement', 'provider_export')",
            name="ck_account_valuation_observations_source_kind",
        ),
        CheckConstraint(
            "length(currency) = 3",
            name="ck_account_valuation_observations_currency_length",
        ),
        CheckConstraint(
            "length(source_provider) > 0 AND length(source_reference) > 0",
            name="ck_account_valuation_observations_source_locator_present",
        ),
        CheckConstraint(
            "source_record_id IS NOT NULL OR source_payload_sha256 IS NOT NULL",
            name="ck_account_valuation_observations_source_identity",
        ),
        CheckConstraint(
            "source_payload_sha256 IS NULL OR length(source_payload_sha256) = 64",
            name="ck_account_valuation_observations_payload_sha256_length",
        ),
        CheckConstraint(
            "is_empty = 0 OR (is_complete = 1 AND total_value = 0 AND "
            "(cash_value IS NULL OR cash_value = 0))",
            name="ck_account_valuation_observations_empty_zero",
        ),
        Index(
            "ix_account_valuation_observations_account_date",
            "account_id",
            "as_of_date",
        ),
    )

    valuation_observation_id: Mapped[int] = mapped_column(primary_key=True)
    observation_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="CASCADE"), nullable=False
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    # Some providers expose only a business date. Preserve their exact
    # timestamp when supplied without manufacturing one when it is absent.
    as_of_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_value: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    cash_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    # Provider endpoint/field or statement/page locator. This is private
    # evidence metadata and must not be emitted in logs.
    source_reference: Mapped[str] = mapped_column(String(512), nullable=False)
    source_record_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_payload_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    normalization_version: Mapped[str] = mapped_column(
        String(16), default="1", server_default="1", nullable=False
    )
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_empty: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Security(Base):
    """One row per unique security Plaid has reported."""

    __tablename__ = "securities"
    __table_args__ = (Index("ix_securities_instrument_id", "instrument_id"),)

    security_id: Mapped[int] = mapped_column(primary_key=True)
    plaid_security_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    ticker: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    cusip: Mapped[str | None] = mapped_column(String, nullable=True)
    isin: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    type: Mapped[str | None] = mapped_column(String, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    is_cash_equivalent: Mapped[bool] = mapped_column(default=False, nullable=False)
    option_contract_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    instrument_id: Mapped[int | None] = mapped_column(Integer, nullable=True, deferred=True)


class HoldingSnapshot(Base):
    """A daily snapshot of a single (account, security) position.

    The forward time series of portfolio composition. Written by `jobs.snapshot`
    once per day after market close. Composite primary key prevents duplicate
    rows for the same date/account/security.
    """

    __tablename__ = "holdings_snapshots"
    __table_args__ = (
        Index("ix_holdings_snapshots_date", "snapshot_date"),
        Index("ix_holdings_snapshots_account", "account_id", "snapshot_date"),
    )

    snapshot_date: Mapped[date] = mapped_column(Date, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="CASCADE"), primary_key=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="RESTRICT"), primary_key=True
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 10), nullable=False)
    quantity_unit: Mapped[str] = mapped_column(
        String(32), default="unknown", server_default="unknown", nullable=False
    )
    institution_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    institution_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    # 'broker' = pass-through of Plaid/SnapTrade snapshot; 'manual' = synthesized
    # by the app to smooth over a known data gap. See migration 0009.
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="broker", server_default="broker"
    )


class InvestmentTransaction(Base):
    """A single buy / sell / dividend / transfer event from Plaid.

    Plaid retains up to 24 months. Used to backfill the time series in concert
    with `prices`. `plaid_investment_transaction_id` is the natural primary key
    so re-pulling never duplicates.
    """

    __tablename__ = "investment_transactions"
    __table_args__ = (
        Index("ix_inv_tx_account_date", "account_id", "date"),
        Index("ix_inv_tx_date", "date"),
        Index("ix_inv_tx_security_date", "security_id", "date"),
        Index("ix_inv_tx_date_id", "date", "plaid_investment_transaction_id"),
    )

    plaid_investment_transaction_id: Mapped[str] = mapped_column(String, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="CASCADE"), nullable=False
    )
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.security_id", ondelete="RESTRICT"), nullable=True
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 10), nullable=False, default=Decimal(0))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    fees: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    type: Mapped[str] = mapped_column(String, nullable=False)
    subtype: Mapped[str | None] = mapped_column(String, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)
    # 'broker' = pass-through of Plaid/SnapTrade tx; 'manual' = synthesized by
    # the app (typically ACATS in/out matching pair). See migration 0009.
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="broker", server_default="broker"
    )


class PriceSource(StrEnum):
    """Provider that supplied a persisted daily security price."""

    UNKNOWN = "unknown"
    YFINANCE = "yfinance"
    STOOQ = "stooq"


class PriceAdjustmentBasis(StrEnum):
    """Corporate-action and distribution adjustment applied to a price."""

    UNKNOWN = "unknown"
    RAW_UNADJUSTED = "raw_unadjusted"
    SPLIT_ADJUSTED = "split_adjusted"
    TOTAL_RETURN_ADJUSTED = "total_return_adjusted"


class Price(Base):
    """Daily close price for a security with durable provenance.

    Used to value past positions when reconstructing portfolio history from
    transactions. `source` names the provider and `adjustment_basis` records
    the price-series semantics. Legacy/unverified rows use `unknown`; consumers
    must not infer provenance from the mere presence of a row. Composite PK on
    (security_id, date).
    """

    __tablename__ = "prices"
    __table_args__ = (
        CheckConstraint(
            "source IN ('unknown', 'yfinance', 'stooq')",
            name="ck_prices_source",
        ),
        CheckConstraint(
            "adjustment_basis IN "
            "('unknown', 'raw_unadjusted', 'split_adjusted', 'total_return_adjusted')",
            name="ck_prices_adjustment_basis",
        ),
    )

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), primary_key=True
    )
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    close: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=PriceSource.UNKNOWN.value,
        server_default=PriceSource.UNKNOWN.value,
    )
    adjustment_basis: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=PriceAdjustmentBasis.UNKNOWN.value,
        server_default=PriceAdjustmentBasis.UNKNOWN.value,
    )

    @property
    def is_position_price_trade_eligible(self) -> bool:
        """Whether this row can compare a position close with as-traded prices."""
        return (
            self.source == PriceSource.YFINANCE.value
            and self.adjustment_basis == PriceAdjustmentBasis.SPLIT_ADJUSTED.value
            and self.close > 0
        )

    @classmethod
    def position_price_trade_eligibility_clause(cls) -> ColumnElement[bool]:
        """SQL predicate matching rows eligible for price/trade comparisons."""
        return and_(
            cls.source == PriceSource.YFINANCE.value,
            cls.adjustment_basis == PriceAdjustmentBasis.SPLIT_ADJUSTED.value,
            cls.close > 0,
        )


class StockSplit(Base):
    """A corporate stock-split event for a security.

    `ratio` is the yfinance convention: shares-after / shares-before for one
    pre-split share — 4.0 for a 4:1 forward split, 0.125 for a 1:8 reverse.
    Historical transaction/snapshot QUANTITIES are recorded in as-traded
    units. Position-return consumers use these events to normalize quantities
    into current split units before comparing them with yfinance's
    split-adjusted Close — see `services/splits.py`. Refreshed by `jobs.splits`
    from yfinance `.splits`. Composite PK so a re-fetch upserts.
    """

    __tablename__ = "stock_splits"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), primary_key=True
    )
    split_date: Mapped[date] = mapped_column(Date, primary_key=True)
    ratio: Mapped[Decimal] = mapped_column(Numeric(20, 10), nullable=False)


class Benchmark(Base):
    """Daily marks for a benchmark index (SPY, QQQ, etc.).

    `close` is the raw price close (split-adjusted, dividends NOT reinvested)
    — kept for display and data-quality coverage. `total_return_close` is the
    dividend-reinvested adjusted close (yfinance `Adj Close`); it's the series
    return/counterfactual math should use so the comparison is total-return
    on both sides. A buy-and-hold of SPY earns its ~1.3 %/yr dividend, so a
    price-only counterfactual understates the benchmark and over-credits the
    user's alpha. `total_return_close` is nullable for rows written before
    migration 0021 — consumers `coalesce` to `close` until a re-fetch
    (`python -m portfolio_tracker.jobs.benchmarks --start <earliest>`)
    backfills it.
    """

    __tablename__ = "benchmarks"
    __table_args__ = (Index("ix_benchmarks_date_symbol", "date", "symbol"),)

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    close: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    total_return_close: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)


class PortfolioValueDaily(Base):
    """Cached daily totals derived from holdings_snapshots.

    Recomputed by the performance service whenever snapshots change. Storing
    the derivation lets the chart endpoint return in O(days) rather than
    rescanning every snapshot row.
    """

    __tablename__ = "portfolio_values_daily"

    date: Mapped[date] = mapped_column(Date, primary_key=True)
    total_value: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    total_cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # "snapshot" | "backfill"


class SnapTradeUser(Base):
    """SnapTrade-registered user, one row per profile.

    SnapTrade's auth model is per-user: a user_id maps to a user_secret, and
    the same user can hold many brokerage authorizations (Fidelity + Schwab +
    ...). We persist the secret here so it survives across the open-portal /
    return / sync flow — losing the secret means the SnapTrade user is
    unreachable from our backend (re-registering returns the same secret in
    the SDK, but only if the user was deleted first).

    `user_secret_encrypted` is stored encrypted via `crypto.encrypt_token`.
    """

    __tablename__ = "snaptrade_users"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    user_secret_encrypted: Mapped[str] = mapped_column(String, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CostBasisOverride(Base):
    """Authoritative cost basis for an (account, security) pair.

    Used when broker-reported cost_basis is missing, $0 from an ACATS
    transfer, or otherwise wrong. The consolidated-holdings endpoint
    prefers this row when present — see `source` for who set it.

    `total_cost_basis` is the TOTAL dollars paid (price × shares + fees),
    matching Plaid's convention.

    `source` distinguishes who/what set the override:
      * `manual`          — user-entered via API/UI
      * `inferred_acats`  — derived from source-account buy history at
                            ACATS transfer date (rows written by a retired
                            one-time script)
      * `inferred_1099`   — reserved for future 1099-B based inference
    The marker is on the row itself (not on a separate registry) so any
    downstream consumer can filter by origin without consulting other tables.

    `acquired_at` is the date the user (or ACATS source broker) actually
    bought the shares. Used as the anchor for synthetic SPY buys in the
    Trade Timeline and as the pre-window quantity anchor in Position
    Alpha for shares acquired before the system started tracking them.
    NULL means "unknown — fall back to earliest snapshot date as proxy",
    which preserves the prior behavior.

    `basis_quantity` is the share count the total was entered for, and
    `as_of_date` the snapshot it was read from. A total stops being right once
    shares are bought or sold, so consumers compare `basis_quantity` with the
    held quantity (`services/cost_basis.py`). NULL on rows written before
    migration 0036: those cannot be checked.
    """

    __tablename__ = "cost_basis_overrides"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="CASCADE"), primary_key=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), primary_key=True
    )
    total_cost_basis: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="manual",
        server_default="manual",
    )
    acquired_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    basis_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 10), nullable=True)
    as_of_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class OpenTaxLot(Base):
    """One open tax lot imported from a broker's unrealized gain/loss export.

    Lots for an (account, security) pair win over `cost_basis_overrides` and the
    broker snapshot (`services/cost_basis.py`). An import replaces the pair's
    rows as a set, so every row of a pair shares one `import_batch_id`.

    `adjusted_cost_basis` is the total used for P&L (after wash-sale and other
    broker adjustments); `cost_basis` is the original total when the file states
    both. `quantity` and both totals are negative for a short lot.
    """

    __tablename__ = "open_tax_lots"
    __table_args__ = (Index("ix_open_tax_lots_account_security", "account_id", "security_id"),)

    lot_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="CASCADE"), nullable=False, index=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), nullable=False, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 10), nullable=False)
    acquisition_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    cost_basis: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    adjusted_cost_basis: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    covered: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    wash_sale_disallowed: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    # "short" | "long" | "unknown"
    term: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="broker_csv", server_default="broker_csv"
    )
    broker_format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    import_batch_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class PolicyWeight(Base):
    """User's policy-portfolio target weight for a ticker.

    The "policy benchmark" is a synthetic portfolio that matches the user's
    intended asset allocation rather than a single-index proxy. It's the
    right comparison for someone who is intentionally diversifying (e.g.,
    international + treasuries to dilute concentrated employer stock) —
    "did I beat my own policy?" is more meaningful than "did I beat SPY?"

    Weights are stored in basis points (1 bp = 0.01%), so 6000 = 60.00%.
    Integer math avoids float-comparison issues; UI displays as percent.
    """

    __tablename__ = "policy_weights"

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    weight_bps: Mapped[int] = mapped_column(nullable=False)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class PolicyState(Base):
    """Singleton revision and benchmark-invalidation state for policy weights."""

    __tablename__ = "policy_state"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_policy_state_singleton"),
        CheckConstraint("revision >= 0", name="ck_policy_state_revision_nonnegative"),
        CheckConstraint(
            "benchmark_status IN ('current', 'required')",
            name="ck_policy_state_benchmark_status",
        ),
    )

    singleton_id: Mapped[int] = mapped_column(primary_key=True, default=1)
    revision: Mapped[int] = mapped_column(nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    benchmark_status: Mapped[str] = mapped_column(String(16), nullable=False)
    benchmark_invalidated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class PolicyWriteReceipt(Base):
    """Durable idempotency and audit receipt for a policy replacement."""

    __tablename__ = "policy_write_receipts"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_policy_write_receipts_key"),
        CheckConstraint(
            "outcome IN ('applied', 'unchanged')",
            name="ck_policy_write_receipts_outcome",
        ),
    )

    receipt_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_revision: Mapped[int] = mapped_column(nullable=False)
    accepted_revision: Mapped[int] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TransactionOverride(Base):
    """User-supplied classification override for a single investment_transactions row.

    The TWR / contributions pipeline classifies each tx as external-in,
    external-out, or internal based on (type, subtype) heuristics. Brokers
    are inconsistent — an ACATS transfer may look like a contribution to one
    feed and an internal move to another, causing contribution totals to
    swing across windows. A row here forces the pipeline to use the user's
    classification instead.

    Valid `classification` values (enforced by CHECK constraint):
      * `external_in`   — contribution / deposit
      * `external_out`  — withdrawal / distribution
      * `internal`      — internal move; excluded from cashflow
    """

    __tablename__ = "transaction_overrides"

    plaid_investment_transaction_id: Mapped[str] = mapped_column(
        ForeignKey(
            "investment_transactions.plaid_investment_transaction_id",
            ondelete="CASCADE",
        ),
        primary_key=True,
    )
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class CashFlowSourceType(StrEnum):
    """Authoritative evidence used to reconcile an account's flow history."""

    BROKERAGE_STATEMENT = "brokerage_statement"
    PROVIDER_API = "provider_api"
    PROVIDER_EXPORT = "provider_export"
    OWNER_RECONCILIATION = "owner_reconciliation"


class CashFlowBrokerArchiveCoverage(StrEnum):
    """Assurance that an attested range represents broker archive history."""

    UNASSERTED = "unasserted"
    PROVIDER_ASSERTED = "provider_asserted"


class CashFlowSourceGapReason(StrEnum):
    """Why a source attestation does not cover part of its declared range."""

    PROVIDER_HISTORY_UNAVAILABLE = "provider_history_unavailable"
    STATEMENT_MISSING = "statement_missing"
    UNRESOLVED_CLASSIFICATION = "unresolved_classification"
    UNRECONCILED_DIFFERENCE = "unreconciled_difference"


class CashFlowAccountMappingBasis(StrEnum):
    """Evidence used to associate a private source with a normalized account."""

    PROVIDER_ACCOUNT_ID = "provider_account_id"
    STATEMENT_ACCOUNT_IDENTIFIER = "statement_account_identifier"
    OWNER_CONFIRMED = "owner_confirmed"


class CashFlowEvidenceConfidence(StrEnum):
    """Review confidence retained with account mappings and flow decisions."""

    EXACT = "exact"
    HIGH = "high"
    PROVISIONAL = "provisional"


class CashFlowSourceLocatorKind(StrEnum):
    """Stable locator shape for one immutable Source event."""

    ROW = "row"
    PAGE_LINE = "page_line"
    PROVIDER_RECORD = "provider_record"


class CashFlowSourceAmountSignBasis(StrEnum):
    """Meaning of the amount sign as observed in a Source event."""

    STATEMENT_PRINTED = "statement_printed"
    PROVIDER_REPORTED = "provider_reported"
    NORMALIZED_EXTERNAL = "normalized_external"


class CashFlowResolutionKind(StrEnum):
    """How a Source event resolves into the normalized transaction authority."""

    PROVIDER_EXACT = "provider_exact"
    STATEMENT_SUPPLEMENT = "statement_supplement"
    INTERNAL = "internal"
    EXCLUDED = "excluded"
    UNRESOLVED = "unresolved"
    PROVIDER_SUPERSEDES_SUPPLEMENT = "provider_supersedes_supplement"


class CashFlowEffectiveDateBasis(StrEnum):
    """Source date selected for end-of-day Modified-Dietz weighting."""

    SOURCE_ACTIVITY = "source_activity"
    SOURCE_PROCESS = "source_process"
    SOURCE_SETTLEMENT = "source_settlement"
    PROVIDER_POSTING = "provider_posting"
    OWNER_RESOLVED = "owner_resolved"


class CashFlowDecisionAuthority(StrEnum):
    """Authority responsible for a Reconciliation decision."""

    PROVIDER = "provider"
    BROKERAGE_STATEMENT = "brokerage_statement"
    OWNER_APPROVED = "owner_approved"


class CashFlowReconciliationRunStatus(StrEnum):
    """Durable lifecycle of one approved reconciliation plan."""

    PREVIEWED = "previewed"
    APPLIED = "applied"


class CashFlowReconciliationRunDecisionKind(StrEnum):
    """How a decision participated in one reconciliation run."""

    CREATED = "created"
    SUPERSEDED = "superseded"
    VERIFIED = "verified"


class CashFlowReconciliationTransactionMutationKind(StrEnum):
    """Normalized transaction-side mutation performed by a reconciliation run."""

    TRANSACTION_INSERT = "transaction_insert"
    OVERRIDE_INSERT = "override_insert"
    OVERRIDE_UPDATE = "override_update"


class CashFlowSourceAttestation(Base):
    """Owner-approved evidence that reconciles one account over a date range.

    Coverage dates are inclusive source-history dates. Performance uses an
    end-of-day opening value, so a requested ``[start, end]`` return requires
    attested flow-source coverage over ``[start + 1 day, end]``.

    ``source_reference`` identifies the private evidence without storing it;
    ``source_sha256`` makes later replacement detectable. A row counts only
    after approval and only while it has not been superseded. Corrections are
    append-only: insert the replacement, then link the old row to it.
    """

    __tablename__ = "cashflow_source_attestations"
    __table_args__ = (
        CheckConstraint(
            "coverage_start <= coverage_end",
            name="ck_cashflow_source_attestations_date_order",
        ),
        CheckConstraint(
            "source_type IN ('brokerage_statement', 'provider_api', 'provider_export', "
            "'owner_reconciliation')",
            name="ck_cashflow_source_attestations_source_type",
        ),
        CheckConstraint(
            "broker_archive_coverage IS NULL OR broker_archive_coverage IN "
            "('unasserted', 'provider_asserted')",
            name="ck_cashflow_source_attestations_broker_archive_coverage",
        ),
        CheckConstraint(
            "length(source_sha256) = 64",
            name="ck_cashflow_source_attestations_sha256_length",
        ),
        CheckConstraint(
            "approved_at IS NULL OR approved_at >= captured_at",
            name="ck_cashflow_source_attestations_approval_order",
        ),
        CheckConstraint(
            "(superseded_at IS NULL AND superseded_by_attestation_id IS NULL) OR "
            "(superseded_at IS NOT NULL AND superseded_by_attestation_id IS NOT NULL)",
            name="ck_cashflow_source_attestations_supersession_pair",
        ),
        CheckConstraint(
            "account_identity_sha256 IS NULL OR length(account_identity_sha256) = 64",
            name="ck_cashflow_source_attestations_account_sha256_length",
        ),
        CheckConstraint(
            "account_mapping_basis IS NULL OR account_mapping_basis IN "
            "('provider_account_id', 'statement_account_identifier', 'owner_confirmed')",
            name="ck_cashflow_source_attestations_mapping_basis",
        ),
        CheckConstraint(
            "account_mapping_confidence IS NULL OR account_mapping_confidence IN "
            "('exact', 'high', 'provisional')",
            name="ck_cashflow_source_attestations_mapping_confidence",
        ),
        CheckConstraint(
            "source_row_count IS NULL OR source_row_count >= 0",
            name="ck_cashflow_source_attestations_source_row_count",
        ),
        CheckConstraint(
            "cashflow_candidate_count IS NULL OR cashflow_candidate_count >= 0",
            name="ck_cashflow_source_attestations_candidate_count",
        ),
        CheckConstraint(
            "source_row_count IS NULL OR cashflow_candidate_count IS NULL OR "
            "cashflow_candidate_count <= source_row_count",
            name="ck_cashflow_source_attestations_candidate_within_rows",
        ),
        CheckConstraint(
            "source_event_set_sha256 IS NULL OR length(source_event_set_sha256) = 64",
            name="ck_cashflow_source_attestations_event_set_sha256_length",
        ),
        CheckConstraint(
            "manifest_sha256 IS NULL OR length(manifest_sha256) = 64",
            name="ck_cashflow_source_attestations_manifest_sha256_length",
        ),
        CheckConstraint(
            "(account_identity_sha256 IS NULL AND account_mapping_basis IS NULL AND "
            "account_mapping_confidence IS NULL AND source_format IS NULL AND "
            "parser_version IS NULL AND source_timezone IS NULL AND source_row_count IS NULL AND "
            "cashflow_candidate_count IS NULL AND source_event_set_sha256 IS NULL AND "
            "manifest_sha256 IS NULL) OR "
            "(account_identity_sha256 IS NOT NULL AND account_mapping_basis IS NOT NULL AND "
            "account_mapping_confidence IS NOT NULL AND source_format IS NOT NULL AND "
            "parser_version IS NOT NULL AND source_timezone IS NOT NULL AND "
            "source_row_count IS NOT NULL AND cashflow_candidate_count IS NOT NULL AND "
            "source_event_set_sha256 IS NOT NULL AND manifest_sha256 IS NOT NULL)",
            name="ck_cashflow_source_attestations_provenance_bundle",
        ),
        Index(
            "ix_cashflow_source_attestations_account_dates",
            "account_id",
            "coverage_start",
            "coverage_end",
        ),
    )

    attestation_id: Mapped[int] = mapped_column(primary_key=True)
    attestation_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="RESTRICT"), nullable=False
    )
    coverage_start: Mapped[date] = mapped_column(Date, nullable=False)
    coverage_end: Mapped[date] = mapped_column(Date, nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # Provider API rows set this explicitly. NULL legacy statement/export rows
    # retain source-type semantics and are interpreted by the coverage reader.
    broker_archive_coverage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_reference: Mapped[str] = mapped_column(String(512), nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    methodology_version: Mapped[str] = mapped_column(String(16), nullable=False, default="1")
    # Nullable as one coherent bundle so migration-0025 rows remain readable but
    # later certification logic can fail closed until exact event provenance is
    # imported from the owner-approved private source.
    account_identity_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_mapping_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    account_mapping_confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_format: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parser_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cashflow_candidate_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_event_set_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_by_attestation_id: Mapped[int | None] = mapped_column(
        ForeignKey("cashflow_source_attestations.attestation_id", ondelete="RESTRICT"),
        nullable=True,
    )


class CashFlowSourceGap(Base):
    """An explicitly unresolved interval inside one source attestation."""

    __tablename__ = "cashflow_source_gaps"
    __table_args__ = (
        CheckConstraint(
            "gap_start <= gap_end",
            name="ck_cashflow_source_gaps_date_order",
        ),
        CheckConstraint(
            "reason_code IN "
            "('provider_history_unavailable', 'statement_missing', "
            "'unresolved_classification', 'unreconciled_difference')",
            name="ck_cashflow_source_gaps_reason_code",
        ),
        Index("ix_cashflow_source_gaps_attestation", "attestation_id"),
    )

    gap_id: Mapped[int] = mapped_column(primary_key=True)
    attestation_id: Mapped[int] = mapped_column(
        ForeignKey("cashflow_source_attestations.attestation_id", ondelete="CASCADE"),
        nullable=False,
    )
    gap_start: Mapped[date] = mapped_column(Date, nullable=False)
    gap_end: Mapped[date] = mapped_column(Date, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(48), nullable=False)


class CashFlowSourceEvent(Base):
    """One immutable Source event from an attested document or provider record."""

    __tablename__ = "cashflow_source_events"
    __table_args__ = (
        CheckConstraint(
            "length(source_event_id) = 64",
            name="ck_cashflow_source_events_id_length",
        ),
        CheckConstraint(
            "length(source_row_sha256) = 64",
            name="ck_cashflow_source_events_row_sha256_length",
        ),
        CheckConstraint(
            "source_locator_kind IN ('row', 'page_line', 'provider_record')",
            name="ck_cashflow_source_events_locator_kind",
        ),
        CheckConstraint(
            "source_amount_sign_basis IN "
            "('statement_printed', 'provider_reported', 'normalized_external')",
            name="ck_cashflow_source_events_amount_sign_basis",
        ),
        CheckConstraint(
            "activity_date IS NOT NULL OR process_date IS NOT NULL OR settlement_date IS NOT NULL",
            name="ck_cashflow_source_events_has_date",
        ),
        CheckConstraint(
            "(source_locator_kind = 'row' AND source_row_ordinal IS NOT NULL AND "
            "source_page IS NULL AND source_line IS NULL) OR "
            "(source_locator_kind = 'page_line' AND source_row_ordinal IS NULL AND "
            "source_page IS NOT NULL AND source_line IS NOT NULL) OR "
            "(source_locator_kind = 'provider_record' AND source_row_ordinal IS NULL AND "
            "source_page IS NULL AND source_line IS NULL AND source_record_id IS NOT NULL)",
            name="ck_cashflow_source_events_locator_shape",
        ),
        CheckConstraint(
            "source_row_ordinal IS NULL OR source_row_ordinal > 0",
            name="ck_cashflow_source_events_row_ordinal_positive",
        ),
        CheckConstraint(
            "source_page IS NULL OR source_page > 0",
            name="ck_cashflow_source_events_page_positive",
        ),
        CheckConstraint(
            "source_line IS NULL OR source_line > 0",
            name="ck_cashflow_source_events_line_positive",
        ),
        UniqueConstraint(
            "attestation_id",
            "source_locator_kind",
            "source_locator",
            name="uq_cashflow_source_events_attestation_locator",
        ),
        Index("ix_cashflow_source_events_attestation", "attestation_id"),
        Index("ix_cashflow_source_events_activity_date", "activity_date"),
        Index("ix_cashflow_source_events_record_id", "source_record_id"),
    )

    source_event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    attestation_id: Mapped[int] = mapped_column(
        ForeignKey("cashflow_source_attestations.attestation_id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_record_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_locator_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_locator: Mapped[str] = mapped_column(String(512), nullable=False)
    source_row_ordinal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_row_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    activity_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    process_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    settlement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    source_amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    source_amount_sign_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    source_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CashFlowSourceAttestationEventLink(Base):
    """Many-to-many membership for window-independent provider Source events.

    Statement imports retain their original one-attestation event ownership.
    Provider records can recur in overlapping API windows, so their canonical
    event is linked to each delivery attestation without duplicating identity
    or reconciliation decisions.
    """

    __tablename__ = "cashflow_source_attestation_event_links"
    __table_args__ = (
        Index(
            "ix_cashflow_source_attestation_event_links_event",
            "source_event_id",
        ),
    )

    attestation_id: Mapped[int] = mapped_column(
        ForeignKey("cashflow_source_attestations.attestation_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_event_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_source_events.source_event_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CashFlowReconciliationDecision(Base):
    """Append-only Reconciliation decision for one immutable Source event."""

    __tablename__ = "cashflow_reconciliation_decisions"
    __table_args__ = (
        CheckConstraint(
            "length(decision_key) = 64",
            name="ck_cashflow_reconciliation_decisions_key_length",
        ),
        CheckConstraint(
            "length(decision_payload_sha256) = 64",
            name="ck_cashflow_reconciliation_decisions_payload_sha256_length",
        ),
        CheckConstraint(
            "resolution_kind IN ('provider_exact', 'statement_supplement', 'internal', "
            "'excluded', 'unresolved', 'provider_supersedes_supplement')",
            name="ck_cashflow_reconciliation_decisions_resolution_kind",
        ),
        CheckConstraint(
            "classification IS NULL OR classification IN "
            "('external_in', 'external_out', 'internal', 'excluded')",
            name="ck_cashflow_reconciliation_decisions_classification",
        ),
        CheckConstraint(
            "decision_authority IN ('provider', 'brokerage_statement', 'owner_approved')",
            name="ck_cashflow_reconciliation_decisions_authority",
        ),
        CheckConstraint(
            "confidence IN ('exact', 'high', 'provisional')",
            name="ck_cashflow_reconciliation_decisions_confidence",
        ),
        CheckConstraint(
            "effective_date_basis IS NULL OR effective_date_basis IN "
            "('source_activity', 'source_process', 'source_settlement', "
            "'provider_posting', 'owner_resolved')",
            name="ck_cashflow_reconciliation_decisions_date_basis",
        ),
        CheckConstraint(
            "(resolution_kind = 'unresolved' AND classification IS NULL AND "
            "signed_external_amount IS NULL AND effective_date IS NULL AND "
            "effective_date_basis IS NULL AND effective_timezone IS NULL AND "
            "target_transaction_id IS NULL) OR "
            "(resolution_kind != 'unresolved' AND classification IS NOT NULL AND "
            "signed_external_amount IS NOT NULL AND effective_date IS NOT NULL AND "
            "effective_date_basis IS NOT NULL AND effective_timezone IS NOT NULL)",
            name="ck_cashflow_reconciliation_decisions_resolution_fields",
        ),
        CheckConstraint(
            "(classification = 'external_in' AND signed_external_amount > 0) OR "
            "(classification = 'external_out' AND signed_external_amount < 0) OR "
            "(classification IN ('internal', 'excluded') AND signed_external_amount = 0) OR "
            "(classification IS NULL AND signed_external_amount IS NULL)",
            name="ck_cashflow_reconciliation_decisions_amount_direction",
        ),
        CheckConstraint(
            "(resolution_kind IN ('provider_exact', 'statement_supplement', "
            "'provider_supersedes_supplement') AND "
            "classification IN ('external_in', 'external_out') AND "
            "target_transaction_id IS NOT NULL) OR "
            "(resolution_kind = 'internal' AND classification = 'internal' AND "
            "signed_external_amount = 0) OR "
            "(resolution_kind = 'excluded' AND classification = 'excluded' AND "
            "signed_external_amount = 0) OR "
            "(resolution_kind = 'unresolved' AND classification IS NULL AND "
            "signed_external_amount IS NULL AND target_transaction_id IS NULL)",
            name="ck_cashflow_reconciliation_decisions_resolution_semantics",
        ),
        CheckConstraint(
            "(superseded_at IS NULL AND superseded_by_decision_key IS NULL) OR "
            "(superseded_at IS NOT NULL AND superseded_by_decision_key IS NOT NULL)",
            name="ck_cashflow_reconciliation_decisions_supersession_pair",
        ),
        CheckConstraint(
            "superseded_by_decision_key IS NULL OR superseded_by_decision_key != decision_key",
            name="ck_cashflow_reconciliation_decisions_no_self_supersession",
        ),
        UniqueConstraint(
            "source_event_id",
            "decision_key",
            name="uq_cashflow_reconciliation_decisions_event_key",
        ),
        ForeignKeyConstraint(
            ["source_event_id", "superseded_by_decision_key"],
            [
                "cashflow_reconciliation_decisions.source_event_id",
                "cashflow_reconciliation_decisions.decision_key",
            ],
            name="fk_cashflow_reconciliation_decisions_same_event_successor",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_cashflow_reconciliation_decisions_current_event",
            "source_event_id",
            unique=True,
            sqlite_where=text("superseded_at IS NULL"),
        ),
        Index("ix_cashflow_reconciliation_decisions_target", "target_transaction_id"),
    )

    decision_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_event_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_source_events.source_event_id", ondelete="RESTRICT"),
        nullable=False,
    )
    target_transaction_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "investment_transactions.plaid_investment_transaction_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    resolution_kind: Mapped[str] = mapped_column(String(48), nullable=False)
    classification: Mapped[str | None] = mapped_column(String(32), nullable=True)
    signed_external_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_date_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    effective_timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_authority: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    assumption_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    methodology_version: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_by_decision_key: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CashFlowReconciliationRun(Base):
    """Durable receipt for one previewed or applied reconciliation plan."""

    __tablename__ = "cashflow_reconciliation_runs"
    __table_args__ = (
        CheckConstraint(
            "length(run_id) = 64",
            name="ck_cashflow_reconciliation_runs_id_length",
        ),
        CheckConstraint(
            "length(plan_digest) = 64",
            name="ck_cashflow_reconciliation_runs_plan_digest_length",
        ),
        CheckConstraint(
            "length(manifest_set_sha256) = 64",
            name="ck_cashflow_reconciliation_runs_manifest_sha256_length",
        ),
        CheckConstraint(
            "affected_start <= affected_end",
            name="ck_cashflow_reconciliation_runs_date_order",
        ),
        CheckConstraint(
            "(requested_return_start IS NULL AND requested_return_end IS NULL) OR "
            "(requested_return_start IS NOT NULL AND requested_return_end IS NOT NULL AND "
            "requested_return_start < requested_return_end)",
            name="ck_cashflow_reconciliation_runs_requested_return_window",
        ),
        CheckConstraint(
            "affected_account_count >= 0 AND source_event_count >= 0 AND "
            "planned_mutation_count >= 0 AND applied_mutation_count >= 0 AND "
            "applied_mutation_count <= planned_mutation_count",
            name="ck_cashflow_reconciliation_runs_counts",
        ),
        CheckConstraint(
            "status IN ('previewed', 'applied')",
            name="ck_cashflow_reconciliation_runs_status",
        ),
        CheckConstraint(
            "(status = 'previewed' AND applied_at IS NULL AND applied_mutation_count = 0) OR "
            "(status = 'applied' AND approved_at IS NOT NULL AND applied_at IS NOT NULL AND "
            "applied_at >= approved_at AND applied_mutation_count = planned_mutation_count)",
            name="ck_cashflow_reconciliation_runs_status_fields",
        ),
        Index("ix_cashflow_reconciliation_runs_status_created", "status", "created_at"),
    )

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    manifest_set_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    software_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    backup_reference: Mapped[str] = mapped_column(String(512), nullable=False)
    preview_reference: Mapped[str] = mapped_column(String(512), nullable=False)
    affected_start: Mapped[date] = mapped_column(Date, nullable=False)
    affected_end: Mapped[date] = mapped_column(Date, nullable=False)
    requested_return_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    requested_return_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    affected_account_count: Mapped[int] = mapped_column(Integer, nullable=False)
    source_event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    planned_mutation_count: Mapped[int] = mapped_column(Integer, nullable=False)
    applied_mutation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CashFlowReconciliationRunDecision(Base):
    """Append-only membership of one decision in a reconciliation run receipt."""

    __tablename__ = "cashflow_reconciliation_run_decisions"
    __table_args__ = (
        CheckConstraint(
            "membership_kind IN ('created', 'superseded', 'verified')",
            name="ck_cashflow_reconciliation_run_decisions_membership_kind",
        ),
        Index(
            "ix_cashflow_reconciliation_run_decisions_decision",
            "decision_key",
        ),
    )

    run_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_reconciliation_runs.run_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    decision_key: Mapped[str] = mapped_column(
        ForeignKey("cashflow_reconciliation_decisions.decision_key", ondelete="RESTRICT"),
        primary_key=True,
    )
    membership_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CashFlowReconciliationRunTransactionMutation(Base):
    """Append-only before/after receipt for one transaction-side mutation."""

    __tablename__ = "cashflow_reconciliation_run_transaction_mutations"
    __table_args__ = (
        CheckConstraint(
            "mutation_kind IN ('transaction_insert', 'override_insert', 'override_update')",
            name="ck_cashflow_reconciliation_run_tx_mutations_kind",
        ),
        CheckConstraint(
            "before_payload_sha256 IS NULL OR length(before_payload_sha256) = 64",
            name="ck_cashflow_reconciliation_run_tx_mutations_before_sha256_length",
        ),
        CheckConstraint(
            "length(after_payload_sha256) = 64",
            name="ck_cashflow_reconciliation_run_tx_mutations_after_sha256_length",
        ),
        CheckConstraint(
            "(mutation_kind IN ('transaction_insert', 'override_insert') AND "
            "before_payload_sha256 IS NULL) OR "
            "(mutation_kind = 'override_update' AND before_payload_sha256 IS NOT NULL)",
            name="ck_cashflow_reconciliation_run_tx_mutations_payload_shape",
        ),
        Index(
            "ix_cashflow_reconciliation_run_tx_mutations_target",
            "target_transaction_id",
        ),
    )

    run_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_reconciliation_runs.run_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    target_transaction_id: Mapped[str] = mapped_column(
        ForeignKey(
            "investment_transactions.plaid_investment_transaction_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    mutation_kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    before_payload_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    after_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProviderTransactionCorrectionReceipt(Base):
    """Append-only authority for one owner-approved provider-row correction."""

    __tablename__ = "provider_transaction_correction_receipts"
    __table_args__ = (
        CheckConstraint(
            "source_provider IN ('plaid', 'snaptrade')",
            name="ck_provider_tx_correction_receipts_provider",
        ),
        CheckConstraint(
            "source_locator_kind = 'provider_record'",
            name="ck_provider_tx_correction_receipts_locator_kind",
        ),
        CheckConstraint(
            "decision_authority = 'owner_approved'",
            name="ck_provider_tx_correction_receipts_authority",
        ),
        CheckConstraint(
            "length(before_payload_sha256) = 64 AND length(after_payload_sha256) = 64 "
            "AND length(delivery_record_set_sha256) = 64 AND length(backup_sha256) = 64 "
            "AND length(preview_sha256) = 64",
            name="ck_provider_tx_correction_receipts_sha256_lengths",
        ),
        CheckConstraint(
            "length(changed_fields_json) > 2 AND length(before_payload_json) > 2 "
            "AND length(after_payload_json) > 2",
            name="ck_provider_tx_correction_receipts_payloads_present",
        ),
        Index(
            "ix_provider_tx_correction_receipts_record",
            "provider_record_id",
        ),
    )

    run_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_reconciliation_runs.run_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    provider_record_id: Mapped[str] = mapped_column(
        ForeignKey(
            "investment_transactions.plaid_investment_transaction_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="RESTRICT"), nullable=False
    )
    source_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    source_locator_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_fields_json: Mapped[str] = mapped_column(Text, nullable=False)
    before_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    after_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    before_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    after_payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    delivery_record_set_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_authority: Mapped[str] = mapped_column(String(32), nullable=False)
    backup_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    preview_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AccountTaxOverride(Base):
    """The owner's tax type for an account, set on the Accounts page.

    It outlives the account row. Unlinking a connection deletes its accounts,
    and a new link creates new ids, so ``account_id`` becomes NULL instead of
    cascading, and ``institution_name`` + ``account_mask`` keep the identity
    that finds the account again. Rules: `services/account_tax.py`.
    """

    __tablename__ = "account_tax_overrides"
    __table_args__ = (
        CheckConstraint(
            "tax_treatment IN ('taxable', 'pretax', 'roth', 'hsa')",
            name="ck_account_tax_overrides_tax_treatment",
        ),
    )

    override_id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True, unique=True
    )
    institution_name: Mapped[str | None] = mapped_column(String, nullable=True)
    account_mask: Mapped[str | None] = mapped_column(String, nullable=True)
    tax_treatment: Mapped[str] = mapped_column(String(16), nullable=False)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TickerOverride(Base):
    """User-supplied ticker symbol for a security Plaid returned without one.

    Some securities (mutual funds, foreign listings) come back from Plaid
    with no `ticker_symbol`. Without a ticker, the historical-price job
    can't fetch close prices from yfinance, breaking the backfill curve
    for that position. This override lets the user supply a yfinance-
    compatible symbol so backfill works going forward.
    """

    __tablename__ = "ticker_overrides"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), primary_key=True
    )
    ticker: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SecurityClassification(Base):
    """Sector + coarse region for a security — backs the Holdings positioning view.

    Two cuts the broker feeds don't supply: a GICS-style `sector` and a
    coarse `region` (`US` / `International` / `Global`). `jobs.classify_securities`
    fills these from yfinance `.info` for individual equities and writes
    `source='auto'`. Funds/ETFs have no single sector, so the job stamps
    `sector='ETF/Fund'` and leaves `region` NULL. A fund's region comes only
    from a `manual` row backed by its stated mandate (see DEFINITIONS.md);
    `Global` marks a mandate that spans the US and other markets. Crypto gets
    `sector='Crypto'`.

    `source` mirrors `CostBasisOverride`'s convention so a later enrichment
    run never clobbers a human edit:
      * `auto`   — written by the enrichment job from yfinance
      * `manual` — user-entered via the API/UI; the job skips these rows

    One row per security. `sector` / `region` are independently nullable so
    a partial classification (sector known, region unknown) is representable.
    The positioning service treats a missing row — or a NULL field — as the
    explicit "Unclassified" / "Unknown" bucket rather than dropping the
    position, so every dollar still lands in some slice.
    """

    __tablename__ = "security_classifications"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="CASCADE"), primary_key=True
    )
    sector: Mapped[str | None] = mapped_column(String(64), nullable=True)
    region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="auto", server_default="auto"
    )
    notes: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TaxFormImport(Base):
    """One row per imported 1099 PDF. Parent record for all augmentative tax
    data. Owner attribution is via `recipient_name`, so a second household
    member's 1099s fit the same schema without any change."""

    __tablename__ = "tax_form_imports"
    __table_args__ = (Index("ix_tax_form_imports_broker_year", "broker", "tax_year"),)

    import_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker: Mapped[str] = mapped_column(String(32), nullable=False)
    tax_year: Mapped[int] = mapped_column(Integer, nullable=False)
    account_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )
    form_types: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    statement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    recipient_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TaxFormRealizedLot(Base):
    """1099-B sales detail: one row per closed tax lot reported by the broker.
    Contains acquired/disposed dates, qty, proceeds, cost basis, wash sale
    disallowed, gain/loss, term. Authoritative for tax records."""

    __tablename__ = "tax_form_realized_lots"
    __table_args__ = (
        Index("ix_tax_form_realized_lots_import_id", "import_id"),
        Index("ix_tax_form_realized_lots_security_id", "security_id"),
    )

    lot_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    import_id: Mapped[int] = mapped_column(
        ForeignKey("tax_form_imports.import_id", ondelete="CASCADE"), nullable=False
    )
    description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cusip: Mapped[str | None] = mapped_column(String(16), nullable=True)
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.security_id", ondelete="SET NULL"), nullable=True
    )
    acquired_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    acquired_various: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    disposed_date: Mapped[date] = mapped_column(Date, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 10), nullable=False)
    proceeds: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    cost_basis: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    wash_sale_loss_disallowed: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    net_gain_loss: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    # 'short' | 'long' | 'undetermined'
    term: Mapped[str] = mapped_column(String(16), nullable=False)
    # 'A' | 'B' | 'C' | 'D' | 'E' | 'F' per Form 8949
    form_8949_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # 'N' (net of option premium) | 'G' (gross)
    proceeds_net_or_gross: Mapped[str | None] = mapped_column(String(8), nullable=True)
    additional_info: Mapped[str | None] = mapped_column(String(256), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class TaxFormDividend(Base):
    """1099-DIV payment-level detail. Includes qualified/nonqualified
    dividends, foreign tax paid, Section 199A dividends, etc."""

    __tablename__ = "tax_form_dividends"
    __table_args__ = (Index("ix_tax_form_dividends_import_id", "import_id"),)

    div_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    import_id: Mapped[int] = mapped_column(
        ForeignKey("tax_form_imports.import_id", ondelete="CASCADE"), nullable=False
    )
    security_description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cusip: Mapped[str | None] = mapped_column(String(16), nullable=True)
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.security_id", ondelete="SET NULL"), nullable=True
    )
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(64), nullable=False)
    country: Mapped[str | None] = mapped_column(String(8), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class TaxFormInterest(Base):
    """1099-INT detail: interest payments, security lending income, etc."""

    __tablename__ = "tax_form_interest"
    __table_args__ = (Index("ix_tax_form_interest_import_id", "import_id"),)

    int_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    import_id: Mapped[int] = mapped_column(
        ForeignKey("tax_form_imports.import_id", ondelete="CASCADE"), nullable=False
    )
    description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    transaction_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="Interest", server_default="Interest"
    )


class TaxFormRetirementDistribution(Base):
    """1099-R: retirement distributions, rollovers, conversions."""

    __tablename__ = "tax_form_retirement_distributions"
    __table_args__ = (Index("ix_tax_form_retirement_distributions_import_id", "import_id"),)

    dist_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    import_id: Mapped[int] = mapped_column(
        ForeignKey("tax_form_imports.import_id", ondelete="CASCADE"), nullable=False
    )
    gross_distribution: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    taxable_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    federal_tax_withheld: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    state_tax_withheld: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    distribution_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    payer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class OperationRun(Base):
    """One governed operation run: preview digest, idempotency key, and receipt.

    Receipts hold counts, revisions, file names, dates, record IDs, and hashes,
    never balances or holdings. See `services/operations.py`. The settlement-date
    rule also records its moves here (`apply_settlement_date_rule`), and the daily
    refresh records rows that Plaid withdrew (`services/provider_withdrawals.py`).
    """

    __tablename__ = "operation_runs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_operation_runs_idempotency_key"),
        Index("ix_operation_runs_operation_requested_at", "operation", "requested_at"),
    )

    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    receipt_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CanonicalAccount(Base):
    """Permanent provider-independent identity for one real brokerage account."""

    __tablename__ = "canonical_accounts"

    canonical_account_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    institution_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_mask: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AccountProviderLink(Base):
    """Temporal link between a canonical account and an aggregator account ID."""

    __tablename__ = "account_provider_links"
    __table_args__ = (
        UniqueConstraint("provider", "provider_account_id", name="uq_account_provider_links_ext"),
        Index("ix_account_provider_links_canonical", "canonical_account_id"),
        Index("ix_account_provider_links_account", "account_id"),
    )

    link_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    canonical_account_id: Mapped[int] = mapped_column(
        ForeignKey("canonical_accounts.canonical_account_id", ondelete="RESTRICT"),
        nullable=False,
    )
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(256), nullable=False)
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Instrument(Base):
    """Canonical cross-provider security identity linked only by CUSIP, ISIN, or OCC."""

    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("canonical_key", name="uq_instruments_canonical_key"),
        Index("ix_instruments_cusip", "cusip"),
        Index("ix_instruments_isin", "isin"),
        Index("ix_instruments_occ_symbol", "occ_symbol"),
        Index("ix_instruments_primary_ticker", "primary_ticker"),
        {"sqlite_autoincrement": True},
    )

    instrument_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    canonical_key: Mapped[str] = mapped_column(String(128), nullable=False)
    cusip: Mapped[str | None] = mapped_column(String(16), nullable=True)
    isin: Mapped[str | None] = mapped_column(String(16), nullable=True)
    occ_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    primary_ticker: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    asset_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_cash_equivalent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class RawCaptureBatch(Base):
    """Immutable provider capture header (holdings or transactions) with sanitized payload."""

    __tablename__ = "raw_capture_batches"
    __table_args__ = (
        CheckConstraint(
            "endpoint IN ('holdings', 'transactions')",
            name="ck_raw_capture_batches_endpoint",
        ),
        CheckConstraint(
            "cash_semantics IN ('settled', 'buying_power', 'unknown')",
            name="ck_raw_capture_batches_cash_semantics",
        ),
        CheckConstraint(
            "length(payload_sha256) = 64",
            name="ck_raw_capture_batches_sha256_len",
        ),
        Index("ix_raw_capture_batches_run_id", "run_id"),
        Index("ix_raw_capture_batches_account_day", "account_id", "market_day"),
        Index("ix_raw_capture_batches_provider_ext", "provider", "provider_account_id", "endpoint"),
    )

    capture_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )
    provider_account_id: Mapped[str] = mapped_column(String(256), nullable=False)
    window_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    window_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    market_day: Mapped[date] = mapped_column(Date, nullable=False)
    market_day_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    in_us_session: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    is_complete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    reported_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fetched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cash_micros: Mapped[Decimal | None] = mapped_column(MoneyMicros, nullable=True)
    cash_semantics: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown", server_default="unknown"
    )
    total_value_micros: Mapped[Decimal | None] = mapped_column(MoneyMicros, nullable=True)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    sanitized_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class HoldingCaptureRow(Base):
    """Immutable per-capture holding observation; same-day re-syncs append new captures."""

    __tablename__ = "holding_capture_rows"
    __table_args__ = (Index("ix_holding_capture_rows_security", "security_id"),)

    capture_id: Mapped[int] = mapped_column(
        ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"), primary_key=True
    )
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.security_id", ondelete="RESTRICT"), primary_key=True
    )
    quantity: Mapped[Decimal] = mapped_column(ExactDecimalText, nullable=False)
    quantity_unit: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unknown", server_default="unknown"
    )
    price_micros: Mapped[Decimal | None] = mapped_column(MoneyMicros, nullable=True)
    value_micros: Mapped[Decimal | None] = mapped_column(MoneyMicros, nullable=True)
    cost_basis_micros: Mapped[Decimal | None] = mapped_column(MoneyMicros, nullable=True)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="USD", server_default="USD"
    )


class ProviderRecordVersion(Base):
    """Interval-tracked version history for provider records (new, restated, withdrawn)."""

    __tablename__ = "provider_record_versions"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_account_id",
            "record_kind",
            "record_id",
            "version_seq",
            name="uq_provider_record_versions_seq",
        ),
        CheckConstraint(
            "closed_reason IS NULL OR closed_reason IN ('restated', 'withdrawn')",
            name="ck_provider_record_versions_closed_reason",
        ),
        CheckConstraint(
            "length(payload_sha256) = 64",
            name="ck_provider_record_versions_sha256_len",
        ),
        Index(
            "ix_provider_record_versions_open",
            "provider",
            "provider_account_id",
            "record_kind",
            "closed_capture_id",
        ),
    )

    version_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(256), nullable=False)
    record_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    record_id: Mapped[str] = mapped_column(String(256), nullable=False)
    version_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    sanitized_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    first_capture_id: Mapped[int] = mapped_column(
        ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"), nullable=False
    )
    last_capture_id: Mapped[int] = mapped_column(
        ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"), nullable=False
    )
    closed_capture_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_capture_batches.capture_id", ondelete="RESTRICT"), nullable=True
    )
    closed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SourceEventMembershipInterval(Base):
    """O(Changes) interval representation of source-event membership across deliveries."""

    __tablename__ = "source_event_membership_intervals"
    __table_args__ = (
        Index("ix_source_event_intervals_account", "account_id", "source_provider"),
        Index("ix_source_event_intervals_event", "source_event_id"),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.account_id", ondelete="RESTRICT"), primary_key=True
    )
    source_provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_event_id: Mapped[str] = mapped_column(
        ForeignKey("cashflow_source_events.source_event_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    first_delivery_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_delivery_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LedgerPublication(Base):
    """Singleton metadata guarding epoch-published materialized ledger tables."""

    __tablename__ = "ledger_publications"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_ledger_publications_singleton"),
        CheckConstraint(
            "length(input_fingerprint_sha256) = 64",
            name="ck_ledger_publications_fingerprint_len",
        ),
    )

    singleton_id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    publication_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    input_fingerprint_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    methodology_version: Mapped[str] = mapped_column(String(32), nullable=False)
    code_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    first_market_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_market_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    account_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False)
    integrity_receipt_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LedgerAccountDay(Base):
    """Materialized per-account market-day valuation row (exact integer micros)."""

    __tablename__ = "ledger_account_days"
    __table_args__ = (Index("ix_ledger_account_days_day", "market_day"),)

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    market_day: Mapped[date] = mapped_column(Date, primary_key=True)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    value_micros: Mapped[Decimal] = mapped_column(MoneyMicros, nullable=False)
    cash_micros: Mapped[Decimal] = mapped_column(MoneyMicros, nullable=False)
    error_micros: Mapped[Decimal] = mapped_column(MoneyMicros, nullable=False)
    unbounded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    observation_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    positions_json: Mapped[str] = mapped_column(Text, nullable=False)
    position_values_json: Mapped[str] = mapped_column(Text, nullable=False)
    faults_json: Mapped[str] = mapped_column(Text, nullable=False)
    totals_exact_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class PublishedExternalFlow(Base):
    """Materialized effective external-flow projection for the current publication."""

    __tablename__ = "published_external_flows"
    __table_args__ = (
        Index("ix_published_external_flows_rev", "publication_revision"),
        Index("ix_published_external_flows_date", "effective_date"),
        Index("ix_published_external_flows_account", "account_id"),
    )

    flow_ord: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    publication_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    flow_id: Mapped[str] = mapped_column(String(128), nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    signed_amount_micros: Mapped[Decimal] = mapped_column(MoneyMicros, nullable=False)
    entry_json: Mapped[str] = mapped_column(Text, nullable=False)


class RefreshRun(Base):
    """Durable value-free audit header for one Fetch -> Publish refresh execution."""

    __tablename__ = "refresh_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'partial', 'failed')",
            name="ck_refresh_runs_status",
        ),
        Index("ix_refresh_runs_started_at", "started_at"),
    )

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    trigger_source: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    published_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class RefreshRunStep(Base):
    """Per-step durable status record inside one RefreshRun (counts & codes only)."""

    __tablename__ = "refresh_run_steps"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ok', 'partial', 'failed', 'skipped')",
            name="ck_refresh_run_steps_status",
        ),
        Index("ix_refresh_run_steps_run_id", "run_id"),
    )

    step_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("refresh_runs.run_id", ondelete="CASCADE"), nullable=False
    )
    step_name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    rows_written: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
