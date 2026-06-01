"""Swissquote transaction-history CSV importer.

The importer targets the German Swissquote transaction CSV export.  It
intentionally does not parse Swissquote PDFs; the CSV contains stable column
names and avoids layout-dependent extraction.
"""

from __future__ import annotations

import csv
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, cast

from opensteuerauszug.config.models import GeneralSettings, SwissquoteAccountSettings
from opensteuerauszug.importers.common import (
    CashAccountEntry,
    PositionHints,
    SecurityNameRegistry,
    SecurityPositionData,
    augment_list_of_bank_accounts,
    augment_list_of_securities,
    build_client,
    parse_swiss_canton,
    resolve_first_last_name,
)
from opensteuerauszug.model.ech0196 import (
    BankAccountPayment,
    DepotNumber,
    Expense,
    ExpenseType,
    Institution,
    ISINType,
    ListOfExpenses,
    SecurityCategory,
    SecurityPayment,
    SecurityStock,
    TaxStatement,
)
from opensteuerauszug.model.position import SecurityPosition
from opensteuerauszug.util import round_accounting

logger = logging.getLogger(__name__)


# Exact German column names from the Swissquote transaction export.
COL_DATE = "Datum"
COL_ORDER_NR = "Auftrag #"
COL_TRANSACTION = "Transaktionen"
COL_SYMBOL = "Symbol"
COL_NAME = "Name"
COL_ISIN = "ISIN"
COL_QUANTITY = "Anzahl"
COL_UNIT_PRICE = "Stückpreis"
COL_COSTS = "Kosten"
COL_ACCRUED_INTEREST = "Aufgelaufene Zinsen"
COL_NET_AMOUNT = "Nettobetrag"
COL_NET_CURRENCY = "Währung Nettobetrag"
COL_ACCOUNT_AMOUNT = "Nettobetrag in der Währung des Kontos"
COL_BALANCE = "Saldo"
COL_ACCOUNT_CURRENCY = "Währung"

REQUIRED_COLUMNS = {
    COL_DATE,
    COL_TRANSACTION,
    COL_ISIN,
    COL_QUANTITY,
    COL_UNIT_PRICE,
    COL_NET_AMOUNT,
    COL_NET_CURRENCY,
    COL_ACCOUNT_AMOUNT,
    COL_BALANCE,
    COL_ACCOUNT_CURRENCY,
}


# Exact German Swissquote labels mapped to importer-internal categories.
TRANSACTION_TYPE_MAP: dict[str, str] = {
    # Trades
    "Kauf": "buy",
    "Verkauf": "sell",
    # Security income
    "Dividende": "dividend",
    "Stockdividende": "stock_dividend",
    "Capital Gain": "capital_gain_distribution",
    "Wertpapierleihe": "securities_lending_income",
    # Interest
    "Zinsen auf Einlagen": "credit_interest",
    "Zinsen auf Belastungen": "debit_interest",
    # Tax / withholding
    "Verrechnungssteuer": "withholding_tax",
    "Quellensteuer": "withholding_tax",
    # Bond / product redemption
    "Rückzahlung": "redemption",
    # Fees
    "Depotgebühren": "custody_fee",
    "Spesen Steuerauszug": "tax_statement_fee",
    # Seen in early test data / exports with a typo in the label.
    "Spesen Steueraszug": "tax_statement_fee",
    "Berichtigung Börsengeb.": "exchange_fee_correction",
    # FX
    "Forex-Belastung": "fx_debit",
    "Forex-Gutschrift": "fx_credit",
    "Fx-Gutschrift Comp.": "fx_credit",
    "Fx-Belastung Comp.": "fx_debit",
    # Cash movements
    "Auszahlung": "withdrawal",
    "Einzahlung": "deposit",
    "Twint": "twint_payment",
    "Zahlung": "payment",
    # Security-affecting rows that need explicit handling before we can
    # safely import them.  Recognising them lets us fail with a precise
    # message instead of silently dropping them as unknown labels.
    "Interne Titelumbuchung": "manual_review",
    "Reverse Split": "manual_review",
    "Fusion": "manual_review",
    "Ausgabe von Anrechten": "manual_review",
    "Vorrechtszeichungsangebot": "manual_review",
    # Crypto cash movement in Swissquote exports; not imported as a security.
    "Crypto Deposit": "deposit",
}

TRADE_TRANSACTION_TYPES = {"buy", "sell", "redemption"}
SECURITY_INCOME_TRANSACTION_TYPES = {
    "dividend",
    "stock_dividend",
    "capital_gain_distribution",
    "securities_lending_income",
}
SECURITY_TRANSACTION_TYPES = (
    TRADE_TRANSACTION_TYPES | SECURITY_INCOME_TRANSACTION_TYPES | {"withholding_tax"}
)
CASH_INCOME_TRANSACTION_TYPES = {"credit_interest", "debit_interest"}
EXPENSE_TRANSACTION_TYPES = {"custody_fee", "tax_statement_fee"}
CASH_TRANSACTION_TYPES = (
    CASH_INCOME_TRANSACTION_TYPES
    | EXPENSE_TRANSACTION_TYPES
    | {
        "exchange_fee_correction",
        "fx_debit",
        "fx_credit",
        "withdrawal",
        "deposit",
        "twint_payment",
        "payment",
    }
)
MANUAL_REVIEW_TRANSACTION_TYPES = {"manual_review"}

EXPENSE_TYPE_BY_TRANSACTION_TYPE = {
    "custody_fee": "22",
    "tax_statement_fee": "10",
}

_DATE_FORMATS = (
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
    "%d.%m.%Y",
    "%Y/%m/%d",
)
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


@dataclass
class SwissquoteTransaction:
    """One parsed row from a Swissquote transaction CSV."""

    line_no: int
    raw_date: str
    date: date
    order_nr: str
    transaction_type_raw: str
    transaction_type: str
    symbol: str
    name: str
    isin: str
    quantity: Decimal
    unit_price: Decimal
    costs: Decimal
    accrued_interest: Decimal
    net_amount: Decimal
    net_currency: str
    account_amount: Decimal
    account_currency: str
    balance: Optional[Decimal]

    is_security_row: bool = field(init=False)
    is_cash_row: bool = field(init=False)
    is_income_row: bool = field(init=False)
    is_expense_row: bool = field(init=False)
    requires_manual_review: bool = field(init=False)

    def __post_init__(self) -> None:
        self.is_security_row = self.transaction_type in SECURITY_TRANSACTION_TYPES
        self.is_cash_row = self.transaction_type in CASH_TRANSACTION_TYPES
        self.is_income_row = self.transaction_type in (
            SECURITY_INCOME_TRANSACTION_TYPES | CASH_INCOME_TRANSACTION_TYPES
        )
        self.is_expense_row = self.transaction_type in EXPENSE_TRANSACTION_TYPES
        self.requires_manual_review = self.transaction_type in MANUAL_REVIEW_TRANSACTION_TYPES

    @property
    def currency(self) -> str:
        """Backward-compatible alias for the account currency."""
        return self.account_currency


def _parse_decimal(value: str) -> Decimal:
    """Parse Swissquote/German/Swiss formatted decimals."""
    if value is None or not str(value).strip():
        return Decimal("0")
    s = str(value).strip().replace("'", "")
    if "," in s and "." in s:
        if s.rindex(",") > s.rindex("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Cannot parse numeric value {value!r}") from exc


def _parse_optional_decimal(value: str) -> Optional[Decimal]:
    if value is None or not str(value).strip():
        return None
    return _parse_decimal(value)


def _parse_date(value: str) -> date:
    import datetime as _dt

    value = value.strip()
    for fmt in _DATE_FORMATS:
        try:
            return _dt.datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Cannot parse date: {value!r}")


def _detect_encoding(filepath: Path) -> str:
    raw = filepath.read_bytes()
    try:
        raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8-sig"


def _detect_delimiter(filepath: Path, encoding: str) -> str:
    with open(filepath, encoding=encoding) as fh:
        sample = fh.read(4096)
    return "\t" if sample.count("\t") >= sample.count(";") else ";"


def _normalise_row(row: dict[str, Optional[str]]) -> dict[str, str]:
    return {(key or "").strip(): (value or "").strip() for key, value in row.items()}


def _valid_isin(isin: str) -> bool:
    return bool(_ISIN_RE.match(isin.upper()))


def _country_from_isin(isin: str) -> str:
    return isin[:2].upper() if _valid_isin(isin) else "CH"


def _infer_category(name: str) -> SecurityCategory:
    upper = name.upper()
    if any(token in upper for token in ("ETF", "UCITS", "FUND", "SICAV")):
        return "FUND"
    if any(token in upper for token in ("BOND", "NOTE", "OBLIGATION")):
        return "BOND"
    return "SHARE"


def _tax_currency(tx: SwissquoteTransaction) -> str:
    return tx.net_currency or tx.account_currency or "CHF"


def _amount_in_account_currency(tx: SwissquoteTransaction) -> Decimal:
    if tx.account_amount != 0:
        return tx.account_amount
    return tx.net_amount


def parse_swissquote_csv(filepath: Path) -> Iterator[SwissquoteTransaction]:
    """Yield parsed rows from a German Swissquote transaction CSV.

    Unknown transaction labels and malformed numeric/date fields raise
    ``ValueError``.  Tax importers should fail loudly when they encounter a
    row that may be tax-relevant.
    """
    filepath = Path(filepath)
    encoding = _detect_encoding(filepath)
    delimiter = _detect_delimiter(filepath, encoding)
    logger.info(
        "Parsing Swissquote CSV: %s (encoding=%s, delimiter=%r)",
        filepath,
        encoding,
        delimiter,
    )

    with open(filepath, encoding=encoding, newline="") as fh:
        reader = csv.DictReader(fh, delimiter=delimiter, skipinitialspace=True)
        fieldnames = {(field or "").strip() for field in reader.fieldnames or []}
        missing = sorted(REQUIRED_COLUMNS - fieldnames)
        if missing:
            raise ValueError(f"Swissquote CSV is missing required column(s): {', '.join(missing)}")

        for line_no, raw_row in enumerate(reader, start=2):
            row = _normalise_row(raw_row)
            raw_type = row.get(COL_TRANSACTION, "").strip()
            internal_type = TRANSACTION_TYPE_MAP.get(raw_type)
            if internal_type is None:
                raise ValueError(
                    f"Line {line_no}: unknown Transaktionen value {raw_type!r}. "
                    "The row may be tax-relevant; add explicit support before importing."
                )

            raw_date = row.get(COL_DATE, "")
            try:
                parsed_date = _parse_date(raw_date)
                quantity = _parse_decimal(row.get(COL_QUANTITY, ""))
                unit_price = _parse_decimal(row.get(COL_UNIT_PRICE, ""))
                costs = _parse_decimal(row.get(COL_COSTS, ""))
                accrued_interest = _parse_decimal(row.get(COL_ACCRUED_INTEREST, ""))
                net_amount = _parse_decimal(row.get(COL_NET_AMOUNT, ""))
                account_amount = _parse_decimal(row.get(COL_ACCOUNT_AMOUNT, ""))
                balance = _parse_optional_decimal(row.get(COL_BALANCE, ""))
            except ValueError as exc:
                raise ValueError(f"Line {line_no}: {exc}") from exc

            net_currency = row.get(COL_NET_CURRENCY) or row.get(COL_ACCOUNT_CURRENCY) or "CHF"
            account_currency = row.get(COL_ACCOUNT_CURRENCY) or row.get(COL_NET_CURRENCY) or "CHF"

            yield SwissquoteTransaction(
                line_no=line_no,
                raw_date=raw_date,
                date=parsed_date,
                order_nr=row.get(COL_ORDER_NR, ""),
                transaction_type_raw=raw_type,
                transaction_type=internal_type,
                symbol=row.get(COL_SYMBOL, ""),
                name=row.get(COL_NAME, ""),
                isin=row.get(COL_ISIN, "").upper(),
                quantity=quantity,
                unit_price=unit_price,
                costs=costs,
                accrued_interest=accrued_interest,
                net_amount=net_amount,
                net_currency=net_currency.strip().upper(),
                account_amount=account_amount,
                account_currency=account_currency.strip().upper(),
                balance=balance,
            )


class SwissquoteImporter:
    """Convert a Swissquote German transaction CSV into a TaxStatement."""

    def __init__(
        self,
        period_from: Optional[date] = None,
        period_to: Optional[date] = None,
        account_settings_list: Optional[List[SwissquoteAccountSettings]] = None,
        general_settings: Optional[GeneralSettings] = None,
    ) -> None:
        self.period_from = period_from
        self.period_to = period_to
        self.account_settings_list = account_settings_list or []
        self.general_settings = general_settings
        self._account_id = (
            self.account_settings_list[0].account_number if self.account_settings_list else "SQ"
        )

    def import_file(self, filename: str) -> TaxStatement:
        filepath = Path(filename)
        if not filepath.exists():
            raise FileNotFoundError(f"Swissquote CSV not found: {filepath}")

        transactions = sorted(list(parse_swissquote_csv(filepath)), key=self._sort_key)
        logger.info("Loaded %d Swissquote transactions", len(transactions))
        period_from, period_to = self._resolve_period(transactions)
        return self._build_tax_statement(transactions, period_from, period_to)

    @staticmethod
    def _sort_key(tx: SwissquoteTransaction) -> tuple:
        # Income must be available before same-day withholding is attached.
        if tx.transaction_type in SECURITY_INCOME_TRANSACTION_TYPES:
            priority = 10
        elif tx.transaction_type == "withholding_tax":
            priority = 20
        else:
            priority = 0
        return (tx.date, priority, tx.line_no)

    def _resolve_period(self, transactions: Sequence[SwissquoteTransaction]) -> tuple[date, date]:
        if self.period_from and self.period_to:
            return self.period_from, self.period_to
        if self.period_from or self.period_to:
            raise ValueError("Swissquote importer requires both period_from and period_to.")
        if not transactions:
            today = date.today()
            return date(today.year, 1, 1), date(today.year, 12, 31)
        dates = [tx.date for tx in transactions]
        return min(dates), max(dates)

    def _build_tax_statement(
        self,
        transactions: Sequence[SwissquoteTransaction],
        period_from: date,
        period_to: date,
    ) -> TaxStatement:
        positions: Dict[SecurityPosition, SecurityPositionData] = defaultdict(
            lambda: SecurityPositionData({"stocks": [], "payments": []})
        )
        name_registry = SecurityNameRegistry()
        hints_by_position: Dict[SecurityPosition, PositionHints] = {}
        cash_payments: dict[str, List[BankAccountPayment]] = defaultdict(list)
        last_balance_by_currency: dict[str, Decimal] = {}
        expenses: List[Expense] = []

        for tx in transactions:
            if tx.date > period_to:
                continue
            if tx.balance is not None:
                last_balance_by_currency[tx.account_currency] = tx.balance

            if tx.requires_manual_review:
                raise ValueError(
                    f"Line {tx.line_no}: Swissquote transaction {tx.transaction_type_raw!r} "
                    "changes a security position and needs explicit importer support. "
                    "Please review the row manually."
                )

            if tx.is_security_row:
                self._process_security_row(
                    tx,
                    positions,
                    name_registry,
                    hints_by_position,
                    period_from,
                    period_to,
                )
            elif tx.transaction_type in CASH_INCOME_TRANSACTION_TYPES:
                if period_from <= tx.date <= period_to:
                    cash_payments[tx.account_currency].append(
                        BankAccountPayment(
                            paymentDate=tx.date,
                            name=tx.transaction_type_raw,
                            amountCurrency=tx.account_currency,
                            amount=_amount_in_account_currency(tx),
                        )
                    )
            elif tx.transaction_type in EXPENSE_TRANSACTION_TYPES:
                if period_from <= tx.date <= period_to:
                    expense = self._build_expense(tx)
                    if expense is not None:
                        expenses.append(expense)
            elif tx.is_cash_row:
                logger.debug(
                    "Ignoring non-taxable Swissquote cash movement on line %d: %s %s %s",
                    tx.line_no,
                    tx.transaction_type_raw,
                    tx.account_amount,
                    tx.account_currency,
                )

        self._append_reconstructed_balance_stocks(positions, period_from, period_to)

        statement = TaxStatement(
            minorVersion=1,
            periodFrom=period_from,
            periodTo=period_to,
            taxPeriod=period_from.year,
            listOfSecurities=None,
            listOfBankAccounts=None,
        )
        statement.institution = Institution(name="Swissquote Bank AG")
        self._populate_client(statement)

        def _hints_for(sec_pos: SecurityPosition) -> PositionHints:
            return hints_by_position.get(sec_pos, PositionHints())

        augment_list_of_securities(
            statement,
            positions,
            name_registry=name_registry,
            hints_for=_hints_for,
            strict_consistency=False,
            assume_zero_if_no_balances=True,
            opening_stock_name="Opening balance",
            closing_stock_name="Closing balance",
        )

        cash_entries = [
            CashAccountEntry(
                account_id=self._account_id,
                currency=currency,
                closing_balance=balance,
                payments=cash_payments.get(currency, []),
                country="CH",
                name=f"{self._account_id} {currency}",
                number=f"{self._account_id}-{currency}",
            )
            for currency, balance in sorted(last_balance_by_currency.items())
        ]
        augment_list_of_bank_accounts(statement, cash_entries)
        self._populate_expenses(statement, expenses)

        logger.info(
            "Swissquote TaxStatement built: %d security position(s), %d bank account(s), "
            "%d expense(s), period %s to %s",
            len(positions),
            len(cash_entries),
            len(expenses),
            period_from,
            period_to,
        )
        return statement

    def _process_security_row(
        self,
        tx: SwissquoteTransaction,
        positions: Dict[SecurityPosition, SecurityPositionData],
        name_registry: SecurityNameRegistry,
        hints_by_position: Dict[SecurityPosition, PositionHints],
        period_from: date,
        period_to: date,
    ) -> None:
        if not _valid_isin(tx.isin):
            raise ValueError(
                f"Line {tx.line_no}: Swissquote transaction {tx.transaction_type_raw!r} "
                "has no valid ISIN. The row may be tax-relevant and cannot be imported safely."
            )

        sec_pos = self._security_position(tx)
        description = tx.name or tx.symbol or tx.isin
        name_registry.update(sec_pos, description, 8)
        hints_by_position[sec_pos] = PositionHints(
            security_category=_infer_category(description),
            country=_country_from_isin(tx.isin),
        )
        data = positions[sec_pos]

        if tx.transaction_type in ("buy", "sell"):
            quantity = tx.quantity if tx.transaction_type == "buy" else -tx.quantity
            stock = SecurityStock(
                referenceDate=tx.date,
                mutation=True,
                quantity=quantity,
                unitPrice=tx.unit_price if tx.unit_price != 0 else None,
                name=tx.transaction_type_raw,
                orderId=tx.order_nr or None,
                balanceCurrency=_tax_currency(tx),
                quotationType="PIECE",
            )
            data["stocks"].append(stock)
            return

        if tx.transaction_type == "redemption":
            if tx.quantity == 0:
                raise ValueError(
                    f"Line {tx.line_no}: Rückzahlung row has no quantity. "
                    "Please review the redemption manually."
                )
            data["stocks"].append(
                SecurityStock(
                    referenceDate=tx.date,
                    mutation=True,
                    quantity=-tx.quantity,
                    name=tx.transaction_type_raw,
                    orderId=tx.order_nr or None,
                    balanceCurrency=_tax_currency(tx),
                    quotationType="PIECE",
                )
            )
            return

        if tx.transaction_type in SECURITY_INCOME_TRANSACTION_TYPES:
            if period_from <= tx.date <= period_to:
                payment = SecurityPayment(
                    paymentDate=tx.date,
                    name=tx.transaction_type_raw,
                    amountCurrency=_tax_currency(tx),
                    amount=tx.net_amount,
                    quotationType="PIECE",
                    quantity=None,
                    broker_label_original=tx.transaction_type_raw,
                )
                if tx.transaction_type == "securities_lending_income":
                    payment.securitiesLending = True
                data["payments"].append(payment)
            return

        if tx.transaction_type == "withholding_tax":
            if period_from <= tx.date <= period_to:
                self._apply_withholding_tax(data["payments"], tx, _country_from_isin(tx.isin))
            return

    def _security_position(self, tx: SwissquoteTransaction) -> SecurityPosition:
        return SecurityPosition(
            depot=self._account_id,
            isin=ISINType(tx.isin),
            symbol=tx.isin,
            description=tx.name or tx.symbol or tx.isin,
        )

    def _apply_withholding_tax(
        self,
        payments: List[SecurityPayment],
        tx: SwissquoteTransaction,
        country: str,
    ) -> None:
        tax_amount = abs(tx.net_amount) if tx.net_amount < 0 else -tx.net_amount
        tax_currency = _tax_currency(tx)
        payment = self._find_payment_for_withholding(payments, tx, tax_currency)
        if payment is None:
            payment = SecurityPayment(
                paymentDate=tx.date,
                name=tx.transaction_type_raw,
                amountCurrency=tax_currency,
                amount=Decimal("0"),
                quotationType="PIECE",
                quantity=None,
                broker_label_original=tx.transaction_type_raw,
            )
            payments.append(payment)

        if tx.transaction_type_raw == "Verrechnungssteuer" and country == "CH":
            payment.withHoldingTaxClaim = tax_amount
        else:
            payment.nonRecoverableTaxAmountOriginal = tax_amount

    @staticmethod
    def _find_payment_for_withholding(
        payments: List[SecurityPayment],
        tx: SwissquoteTransaction,
        tax_currency: str,
    ) -> Optional[SecurityPayment]:
        for payment in reversed(payments):
            if payment.paymentDate <= tx.date and payment.amountCurrency == tax_currency:
                return payment
        return None

    def _append_reconstructed_balance_stocks(
        self,
        positions: Dict[SecurityPosition, SecurityPositionData],
        period_from: date,
        period_to: date,
    ) -> None:
        end_plus_one = period_to + timedelta(days=1)
        for sec_pos, data in positions.items():
            mutation_stocks = [stock for stock in data["stocks"] if stock.mutation]
            if not mutation_stocks:
                continue
            opening_qty = sum(
                (stock.quantity for stock in mutation_stocks if stock.referenceDate < period_from),
                Decimal("0"),
            )
            period_qty = sum(
                (
                    stock.quantity
                    for stock in mutation_stocks
                    if period_from <= stock.referenceDate <= period_to
                ),
                Decimal("0"),
            )
            closing_qty = opening_qty + period_qty
            if opening_qty < 0 or closing_qty < 0:
                raise ValueError(
                    f"Swissquote history for {sec_pos.isin or sec_pos.symbol} reconstructs "
                    f"opening quantity {opening_qty} and closing quantity {closing_qty}. "
                    "Export the full transaction history back to the first purchase or "
                    "add explicit opening positions before importing."
                )

            currency = self._position_currency(data)
            data["stocks"].append(
                SecurityStock(
                    referenceDate=period_from,
                    mutation=False,
                    quantity=opening_qty,
                    balanceCurrency=currency,
                    quotationType="PIECE",
                    name="Opening balance",
                )
            )
            data["stocks"].append(
                SecurityStock(
                    referenceDate=end_plus_one,
                    mutation=False,
                    quantity=closing_qty,
                    balanceCurrency=currency,
                    quotationType="PIECE",
                    name="Closing balance",
                )
            )

    @staticmethod
    def _position_currency(data: SecurityPositionData) -> str:
        for stock in reversed(data["stocks"]):
            if stock.balanceCurrency:
                return stock.balanceCurrency
        for payment in data["payments"]:
            if payment.amountCurrency:
                return payment.amountCurrency
        return "CHF"

    def _build_expense(self, tx: SwissquoteTransaction) -> Optional[Expense]:
        amount = abs(_amount_in_account_currency(tx))
        if amount == 0:
            return None
        expense_type = cast(ExpenseType, EXPENSE_TYPE_BY_TRANSACTION_TYPE[tx.transaction_type])
        return Expense(
            referenceDate=tx.date,
            name=tx.transaction_type_raw,
            depotNumber=DepotNumber(self._account_id),
            amountCurrency=tx.account_currency,
            amount=amount,
            expenses=amount,
            expensesDeductible=amount,
            expenseType=expense_type,
        )

    @staticmethod
    def _populate_expenses(statement: TaxStatement, expenses: List[Expense]) -> None:
        if not expenses:
            return
        sorted_expenses = sorted(expenses, key=lambda expense: expense.referenceDate or date.min)
        total = round_accounting(
            sum((expense.expenses or Decimal("0") for expense in sorted_expenses), Decimal("0"))
        )
        deductible = round_accounting(
            sum(
                (expense.expensesDeductible or Decimal("0") for expense in sorted_expenses),
                Decimal("0"),
            )
        )
        statement.listOfExpenses = ListOfExpenses(
            expense=sorted_expenses,
            totalExpenses=total,
            totalExpensesDeductible=deductible,
        )

    def _populate_client(self, statement: TaxStatement) -> None:
        settings_source = self.account_settings_list[0] if self.account_settings_list else None
        if settings_source is None:
            settings_source = self.general_settings
        if settings_source is None:
            return

        first_name, last_name = resolve_first_last_name(
            full_name=getattr(settings_source, "full_name", None)
        )
        canton = parse_swiss_canton(getattr(settings_source, "canton", None))
        if canton:
            statement.canton = canton
        client = build_client(
            client_number=self._account_id,
            first_name=first_name,
            last_name=last_name,
        )
        if client is not None:
            statement.client = [client]
