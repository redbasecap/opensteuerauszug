"""Parse Degiro Account.csv into DegiroRow dataclass instances.

Account.csv is exported in reverse-chronological order.  The header row is:

    Date,Time,Value date,Product,ISIN,Description,FX,Change,,Balance,,Order Id

The "Change" and "Balance" column-pairs each occupy two CSV columns: the
named header holds the currency code while the unnamed following column
holds the amount.  We override DictReader fieldnames to expose them as
Change_currency/Change_amount and Balance_currency/Balance_amount.
"""

import csv
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, auto
from typing import Optional

from opensteuerauszug.importers.common.parsing import to_decimal
from opensteuerauszug.importers.shared import (
    CORE_TRANSLATIONS,
    LocalizedClassifier,
    RowKind,
)

ACCOUNT_CSV_FIELDNAMES = [
    "Date",
    "Time",
    "Value date",
    "Product",
    "ISIN",
    "Description",
    "FX",
    "Change_currency",
    "Change_amount",
    "Balance_currency",
    "Balance_amount",
    "Order Id",
]


@dataclass
class DegiroRow:
    date: date
    time: str
    value_date: date
    product: str
    isin: str
    description: str
    fx_rate: Optional[Decimal]
    change_currency: str
    change_amount: Decimal
    balance_currency: str
    balance_amount: Decimal
    order_id: str
    raw_row: int


class DegiroRowKind(Enum):
    BUY_SELL = auto()
    DIVIDEND = auto()
    DIVIDEND_TAX = auto()
    FX_CREDIT = auto()
    FX_DEBIT = auto()
    FEE_TRANSACTION = auto()
    FEE_CONNECTION = auto()
    CORPORATE_CASH = auto()
    DELISTING = auto()
    DEPOSIT = auto()
    FLATEX_INTEREST = auto()
    CASH_SWEEP_IN = auto()
    CASH_SWEEP_OUT = auto()
    DEGIRO_SWEEP = auto()
    UNKNOWN = auto()


# Map portable shared RowKind values to the DEGIRO-specific enum.  Kinds
# that DEGIRO either lumps (BUY/SELL -> BUY_SELL) or names slightly
# differently (WITHHOLDING -> DIVIDEND_TAX, TRANSFER_IN/OUT ->
# CASH_SWEEP_IN/OUT) are normalised here.
_ROWKIND_TO_DEGIRO: dict[RowKind, DegiroRowKind] = {
    RowKind.DIVIDEND: DegiroRowKind.DIVIDEND,
    RowKind.WITHHOLDING: DegiroRowKind.DIVIDEND_TAX,
    RowKind.BUY: DegiroRowKind.BUY_SELL,
    RowKind.SELL: DegiroRowKind.BUY_SELL,
    RowKind.DEPOSIT: DegiroRowKind.DEPOSIT,
    RowKind.TRANSFER_IN: DegiroRowKind.CASH_SWEEP_IN,
    RowKind.TRANSFER_OUT: DegiroRowKind.CASH_SWEEP_OUT,
    RowKind.CORPORATE_ACTION: DegiroRowKind.CORPORATE_CASH,
}

# Shared multilingual classifier for the portable terms (dividends,
# withholding, buy/sell, deposit, transfer in/out, corporate actions).
_CORE_CLASSIFIER = LocalizedClassifier(
    exact=CORE_TRANSLATIONS["exact"],
    prefix=CORE_TRANSLATIONS["prefix"],
)

# DEGIRO-specific exact-match descriptions kept here because they either
# carry a directional split (FX credit vs debit) that the shared
# classifier deliberately collapses, or are broker-proprietary labels
# the shared vocabulary has no equivalent for.
_DEGIRO_EXACT: dict[str, DegiroRowKind] = {
    # FX_CREDIT
    "FX Credit": DegiroRowKind.FX_CREDIT,
    "Credito FX": DegiroRowKind.FX_CREDIT,
    "Crédit FX": DegiroRowKind.FX_CREDIT,
    "FX-Gutschrift": DegiroRowKind.FX_CREDIT,
    # FX_DEBIT
    "FX Debit": DegiroRowKind.FX_DEBIT,
    "Prelievo FX": DegiroRowKind.FX_DEBIT,
    "Débit FX": DegiroRowKind.FX_DEBIT,
    "FX-Belastung": DegiroRowKind.FX_DEBIT,
    # DEGIRO_SWEEP
    "Degiro Cash Sweep Transfer": DegiroRowKind.DEGIRO_SWEEP,
}

# DEGIRO-specific case-sensitive prefixes (DELISTING is broker-shaped).
_DEGIRO_PREFIX: list[tuple[str, DegiroRowKind]] = [
    ("DELISTING:", DegiroRowKind.DELISTING),
]

# Prefix-match descriptions → row kind (case-insensitive).
# Degiro is inconsistent with capitalization across locales, e.g.
# "DEGIRO costi di transazione" vs "DEGIRO Costi di connessione".
_PREFIX_MATCH_NOCASE: list[tuple[str, DegiroRowKind]] = [
    # FEE_TRANSACTION
    ("degiro transaction", DegiroRowKind.FEE_TRANSACTION),
    ("degiro costi di transazione", DegiroRowKind.FEE_TRANSACTION),
    ("degiro frais de transaction", DegiroRowKind.FEE_TRANSACTION),
    ("degiro transaktionsgebühren", DegiroRowKind.FEE_TRANSACTION),
    # FEE_CONNECTION
    ("degiro exchange connection fee", DegiroRowKind.FEE_CONNECTION),
    ("degiro costi di connessione", DegiroRowKind.FEE_CONNECTION),
    ("degiro frais de connexion", DegiroRowKind.FEE_CONNECTION),
    ("degiro börsengebühren", DegiroRowKind.FEE_CONNECTION),
    ("degiro anschlussgebühren", DegiroRowKind.FEE_CONNECTION),
]

# Substring-match descriptions → row kind (case-insensitive).
_CONTAINS_MATCH: list[tuple[str, DegiroRowKind]] = [
    ("flatex interest", DegiroRowKind.FLATEX_INTEREST),
]


def classify_row(row: DegiroRow) -> DegiroRowKind:
    """Return the semantic kind of *row* based on its description field.

    Degiro exports descriptions in the user's account language.
    Supported: English, Italian, French, German.
    """
    desc = row.description

    # Broker-specific exact terms first (FX credit/debit carry direction
    # information the shared classifier collapses).
    kind = _DEGIRO_EXACT.get(desc)
    if kind is not None:
        return kind

    # Portable shared vocabulary.
    shared = _CORE_CLASSIFIER.classify(desc)
    if shared is not RowKind.UNKNOWN:
        mapped = _ROWKIND_TO_DEGIRO.get(shared)
        if mapped is not None:
            return mapped

    for prefix, kind in _DEGIRO_PREFIX:
        if desc.startswith(prefix):
            return kind

    desc_lower = desc.lower()
    for prefix, kind in _PREFIX_MATCH_NOCASE:
        if desc_lower.startswith(prefix):
            return kind

    for substr, kind in _CONTAINS_MATCH:
        if substr in desc_lower:
            return kind

    return DegiroRowKind.UNKNOWN


def _parse_date(s: str) -> date:
    return datetime.strptime(s.strip(), "%d-%m-%Y").date()


def load_account_csv(path: str) -> list[DegiroRow]:
    """Load Account.csv; returns rows in their original reverse-chronological order."""
    rows: list[DegiroRow] = []
    with open(path, encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, fieldnames=ACCOUNT_CSV_FIELDNAMES)
        next(reader)  # skip the actual CSV header row
        for row_num, raw in enumerate(reader, start=2):
            date_str = raw.get("Date", "").strip()
            if not date_str:
                continue
            vd_str = raw.get("Value date", "").strip()
            fx_str = raw.get("FX", "").strip()
            fx_rate = to_decimal(fx_str, "FX", f"row {row_num}") if fx_str else None
            change_str = raw.get("Change_amount", "").strip()
            change_amount = (
                to_decimal(change_str, "Change_amount", f"row {row_num}")
                if change_str
                else Decimal("0")
            )
            balance_str = raw.get("Balance_amount", "").strip()
            balance_amount = (
                to_decimal(balance_str, "Balance_amount", f"row {row_num}")
                if balance_str
                else Decimal("0")
            )
            rows.append(
                DegiroRow(
                    date=_parse_date(date_str),
                    time=raw.get("Time", "").strip(),
                    value_date=(_parse_date(vd_str) if vd_str else _parse_date(date_str)),
                    product=raw.get("Product", "").strip(),
                    isin=raw.get("ISIN", "").strip(),
                    description=raw.get("Description", "").strip(),
                    fx_rate=fx_rate,
                    change_currency=raw.get("Change_currency", "").strip(),
                    change_amount=change_amount,
                    balance_currency=raw.get("Balance_currency", "").strip(),
                    balance_amount=balance_amount,
                    order_id=raw.get("Order Id", "").strip(),
                    raw_row=row_num,
                )
            )
    return rows
