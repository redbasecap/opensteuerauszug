from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from opensteuerauszug.config.models import GeneralSettings, SwissquoteAccountSettings
from opensteuerauszug.importers.swissquote.swissquote_importer import (
    TRANSACTION_TYPE_MAP,
    SwissquoteImporter,
    _parse_date,
    _parse_decimal,
    parse_swissquote_csv,
)

HEADER = (
    "Datum\tAuftrag #\tTransaktionen\tSymbol\tName\tISIN\t"
    "Anzahl\tStückpreis\tKosten\tAufgelaufene Zinsen\tNettobetrag\t"
    "Währung Nettobetrag\tNettobetrag in der Währung des Kontos\tSaldo\tWährung"
)


def _row(
    tx_date: str = "15-01-2024",
    order: str = "1001",
    typ: str = "Kauf",
    symbol: str = "AAPL",
    name: str = "Apple Inc",
    isin: str = "US0378331005",
    qty: str = "10",
    price: str = "100.00",
    costs: str = "0.00",
    accrued: str = "0.00",
    net: str = "-1000.00",
    net_ccy: str = "USD",
    account_net: str = "-880.00",
    balance: str = "9120.00",
    account_ccy: str = "CHF",
) -> str:
    return "\t".join(
        [
            tx_date,
            order,
            typ,
            symbol,
            name,
            isin,
            qty,
            price,
            costs,
            accrued,
            net,
            net_ccy,
            account_net,
            balance,
            account_ccy,
        ]
    )


def _write_csv(tmp_path: Path, rows: list[str], encoding: str = "utf-8") -> Path:
    path = tmp_path / "swissquote.csv"
    path.write_text(HEADER + "\n" + "\n".join(rows) + "\n", encoding=encoding)
    return path


def _importer() -> SwissquoteImporter:
    settings = SwissquoteAccountSettings(
        full_name="Ada Lovelace",
        canton="ZH",
        account_number="SQ123",
        broker_name="swissquote",
        account_name_alias="main",
    )
    return SwissquoteImporter(
        period_from=date(2024, 1, 1),
        period_to=date(2024, 12, 31),
        account_settings_list=[settings],
        general_settings=GeneralSettings(full_name="Ada Lovelace", canton="ZH"),
    )


def _first_security(statement):
    return statement.listOfSecurities.depot[0].security[0]


def test_parse_decimal_formats():
    assert _parse_decimal("1'234.56") == Decimal("1234.56")
    assert _parse_decimal("1.234,56") == Decimal("1234.56")
    assert _parse_decimal("1234,56") == Decimal("1234.56")
    assert _parse_decimal("") == Decimal("0")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("15-01-2024", date(2024, 1, 15)),
        ("2024-01-15", date(2024, 1, 15)),
        ("15.01.2024", date(2024, 1, 15)),
    ],
)
def test_parse_date_formats(raw, expected):
    assert _parse_date(raw) == expected


def test_known_labels_are_mapped():
    for label in [
        "Kauf",
        "Verkauf",
        "Dividende",
        "Quellensteuer",
        "Verrechnungssteuer",
        "Depotgebühren",
        "Spesen Steuerauszug",
        "Spesen Steueraszug",
    ]:
        assert label in TRANSACTION_TYPE_MAP


def test_parse_csv_preserves_security_and_account_currencies(tmp_path):
    path = _write_csv(
        tmp_path,
        [
            _row(
                net="-1'000.50",
                net_ccy="USD",
                account_net="-880.25",
                balance="9'119.75",
                account_ccy="CHF",
            )
        ],
        encoding="cp1252",
    )

    tx = list(parse_swissquote_csv(path))[0]

    assert tx.net_amount == Decimal("-1000.50")
    assert tx.net_currency == "USD"
    assert tx.account_amount == Decimal("-880.25")
    assert tx.account_currency == "CHF"
    assert tx.balance == Decimal("9119.75")


def test_unknown_transaction_type_fails_fast(tmp_path):
    path = _write_csv(tmp_path, [_row(typ="UnbekannterTyp")])

    with pytest.raises(ValueError, match="unknown Transaktionen value"):
        list(parse_swissquote_csv(path))


def test_import_foreign_dividend_with_foreign_withholding_and_expense(tmp_path):
    path = _write_csv(
        tmp_path,
        [
            _row(
                "15-01-2023",
                "1001",
                "Kauf",
                qty="10",
                net="-1000.00",
                net_ccy="USD",
                account_net="-880.00",
                balance="9120.00",
            ),
            _row(
                "20-03-2024",
                "1002",
                "Dividende",
                qty="",
                price="",
                net="10.00",
                net_ccy="USD",
                account_net="8.80",
                balance="9128.80",
            ),
            _row(
                "20-03-2024",
                "1003",
                "Quellensteuer",
                qty="",
                price="",
                net="-1.50",
                net_ccy="USD",
                account_net="-1.32",
                balance="9127.48",
            ),
            _row(
                "31-12-2024",
                "",
                "Depotgebühren",
                symbol="",
                name="",
                isin="",
                qty="",
                price="",
                net="-10.00",
                net_ccy="CHF",
                account_net="-10.00",
                balance="9117.48",
            ),
        ],
    )

    statement = _importer().import_file(str(path))
    security = _first_security(statement)
    payment = security.payment[0]
    bank_account = statement.listOfBankAccounts.bankAccount[0]
    expense = statement.listOfExpenses.expense[0]

    assert statement.institution.name == "Swissquote Bank AG"
    assert statement.canton == "ZH"
    assert statement.client[0].clientNumber == "SQ123"
    assert security.country == "US"
    assert security.currency == "USD"
    assert payment.amountCurrency == "USD"
    assert payment.amount == Decimal("10.00")
    assert payment.nonRecoverableTaxAmountOriginal == Decimal("1.50")
    assert payment.withHoldingTaxClaim is None
    assert bank_account.bankAccountCurrency == "CHF"
    assert bank_account.taxValue.balance == Decimal("9117.48")
    assert expense.expenseType == "22"
    assert expense.expenses == Decimal("10.00")
    assert statement.listOfExpenses.totalExpenses == Decimal("10.000")


def test_import_ch_dividend_uses_verrechnungssteuer_claim(tmp_path):
    path = _write_csv(
        tmp_path,
        [
            _row(
                "15-01-2023",
                "1001",
                "Kauf",
                symbol="NESN",
                name="Nestle SA",
                isin="CH0038863350",
                qty="5",
                price="100.00",
                net="-500.00",
                net_ccy="CHF",
                account_net="-500.00",
                balance="9500.00",
            ),
            _row(
                "20-04-2024",
                "1002",
                "Dividende",
                symbol="NESN",
                name="Nestle SA",
                isin="CH0038863350",
                qty="",
                price="",
                net="65.00",
                net_ccy="CHF",
                account_net="65.00",
                balance="9565.00",
            ),
            _row(
                "20-04-2024",
                "1003",
                "Verrechnungssteuer",
                symbol="NESN",
                name="Nestle SA",
                isin="CH0038863350",
                qty="",
                price="",
                net="-35.00",
                net_ccy="CHF",
                account_net="-35.00",
                balance="9530.00",
            ),
        ],
    )

    statement = _importer().import_file(str(path))
    payment = _first_security(statement).payment[0]

    assert _first_security(statement).country == "CH"
    assert payment.withHoldingTaxClaim == Decimal("35.00")
    assert payment.nonRecoverableTaxAmountOriginal is None


def test_partial_history_negative_position_fails(tmp_path):
    path = _write_csv(
        tmp_path,
        [
            _row(
                "10-02-2024",
                "1001",
                "Verkauf",
                qty="5",
                net="500.00",
                net_ccy="USD",
                account_net="440.00",
                balance="10440.00",
            )
        ],
    )

    with pytest.raises(ValueError, match="Export the full transaction history"):
        _importer().import_file(str(path))


def test_security_affecting_manual_review_row_fails(tmp_path):
    path = _write_csv(
        tmp_path,
        [
            _row(
                "10-02-2024",
                "1001",
                "Reverse Split",
                qty="5",
                net="0.00",
                net_ccy="USD",
                account_net="0.00",
                balance="10000.00",
            )
        ],
    )

    with pytest.raises(ValueError, match="needs explicit importer support"):
        _importer().import_file(str(path))
