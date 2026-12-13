"""Canonical account classification enums, grouping sets, and default tax buckets.

Single source of truth shared by SQLite repository write/read validation,
financial engines (`engines/net_worth.py`, `engines/accounts.py`), and FastMCP
tool schemas (`main.py`). SQLite columns remain flexible `TEXT` without rigid
`CHECK` constraints; write boundaries validate strictly via `AccountType` /
`TaxBucket`, while read paths gracefully fall back so unexpected legacy rows
never crash analytics.
"""

from __future__ import annotations

from enum import Enum


class AccountType(str, Enum):
    """Canonical account types supported by the local SQLite ledger."""

    CHECKING = "checking"
    SAVINGS = "savings"
    CREDIT_CARD = "credit_card"
    TAXABLE = "taxable"
    TRADITIONAL_IRA = "traditional_ira"
    ROTH_IRA = "roth_ira"
    K401 = "401k"
    EU_PENSION = "eu_pension"
    BOND = "bond"
    PRIVATE_NOTE = "private_note"
    MORTGAGE = "mortgage"
    LOAN = "loan"
    OTHER = "other"

    def __str__(self) -> str:
        return self.value


class TaxBucket(str, Enum):
    """Canonical tax-treatment buckets used for asset location and net worth rollups."""

    TAXABLE = "taxable"
    TAX_DEFERRED = "tax_deferred"
    TAX_FREE = "tax_free"
    EU_PENSION = "eu_pension"
    CASH = "cash"
    DEBT = "debt"

    def __str__(self) -> str:
        return self.value


class AccountGroup(str, Enum):
    """High-level presentation group used by Accounts & Holdings Overview."""

    BROKER = "broker"
    RETIREMENT = "retirement"
    BANK = "bank"
    DEBT = "debt"

    def __str__(self) -> str:
        return self.value


BROKER_ACCOUNT_TYPES: frozenset[str] = frozenset(
    {
        AccountType.TAXABLE.value,
        AccountType.BOND.value,
    }
)

RETIREMENT_ACCOUNT_TYPES: frozenset[str] = frozenset(
    {
        AccountType.TRADITIONAL_IRA.value,
        AccountType.ROTH_IRA.value,
        AccountType.K401.value,
        AccountType.EU_PENSION.value,
    }
)

INVESTABLE_ACCOUNT_TYPES: frozenset[str] = BROKER_ACCOUNT_TYPES | RETIREMENT_ACCOUNT_TYPES

RETIREMENT_TAX_BUCKETS: frozenset[str] = frozenset(
    {
        TaxBucket.TAX_DEFERRED.value,
        TaxBucket.TAX_FREE.value,
        TaxBucket.EU_PENSION.value,
    }
)

CASH_ACCOUNT_TYPES: frozenset[str] = frozenset(
    {
        AccountType.CHECKING.value,
        AccountType.SAVINGS.value,
        AccountType.PRIVATE_NOTE.value,
    }
)

CREDIT_CARD_TYPES: frozenset[str] = frozenset({AccountType.CREDIT_CARD.value})

STANDALONE_DEBT_TYPES: frozenset[str] = frozenset(
    {
        AccountType.LOAN.value,
        AccountType.MORTGAGE.value,
    }
)

DEFAULT_TAX_BUCKET_BY_TYPE: dict[AccountType, TaxBucket] = {
    AccountType.CHECKING: TaxBucket.CASH,
    AccountType.SAVINGS: TaxBucket.CASH,
    AccountType.CREDIT_CARD: TaxBucket.DEBT,
    AccountType.TAXABLE: TaxBucket.TAXABLE,
    AccountType.TRADITIONAL_IRA: TaxBucket.TAX_DEFERRED,
    AccountType.ROTH_IRA: TaxBucket.TAX_FREE,
    AccountType.K401: TaxBucket.TAX_DEFERRED,
    AccountType.EU_PENSION: TaxBucket.EU_PENSION,
    AccountType.BOND: TaxBucket.TAXABLE,
    AccountType.PRIVATE_NOTE: TaxBucket.CASH,
    AccountType.MORTGAGE: TaxBucket.DEBT,
    AccountType.LOAN: TaxBucket.DEBT,
    AccountType.OTHER: TaxBucket.TAXABLE,
}


def parse_account_type(raw: AccountType | str | None, *, strict: bool = True) -> AccountType:
    """Parse an `AccountType` strictly on writes or fall back to `AccountType.OTHER` on reads."""
    if isinstance(raw, AccountType):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned:
            try:
                return AccountType(cleaned)
            except ValueError:
                pass
    if strict:
        allowed = ", ".join(member.value for member in AccountType)
        raise ValueError(f"Unsupported account_type {raw!r}. Allowed values: {allowed}.")
    return AccountType.OTHER


def parse_tax_bucket(
    raw: TaxBucket | str | None,
    *,
    strict: bool = True,
    default: TaxBucket = TaxBucket.TAXABLE,
) -> TaxBucket:
    """Parse a `TaxBucket` strictly on writes or fall back to `default` on reads."""
    if isinstance(raw, TaxBucket):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned:
            try:
                return TaxBucket(cleaned)
            except ValueError:
                pass
    if strict:
        allowed = ", ".join(member.value for member in TaxBucket)
        raise ValueError(f"Unsupported tax_bucket {raw!r}. Allowed values: {allowed}.")
    return default


def classify_account_group(
    raw: AccountType | str | None,
    *,
    tax_bucket: TaxBucket | str | None = None,
) -> AccountGroup:
    """Classify an account into `broker`, `retirement`, `bank`, or `debt` matching `net_worth.py`."""
    acct_type = parse_account_type(raw, strict=False).value
    if acct_type in CASH_ACCOUNT_TYPES:
        return AccountGroup.BANK
    if acct_type in CREDIT_CARD_TYPES or acct_type in STANDALONE_DEBT_TYPES:
        return AccountGroup.DEBT
    if acct_type in RETIREMENT_ACCOUNT_TYPES:
        return AccountGroup.RETIREMENT
    if tax_bucket is not None:
        norm_bucket = (
            tax_bucket.value
            if isinstance(tax_bucket, TaxBucket)
            else str(tax_bucket).strip().lower()
        )
        if norm_bucket in RETIREMENT_TAX_BUCKETS:
            return AccountGroup.RETIREMENT
    return AccountGroup.BROKER
