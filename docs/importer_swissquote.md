# Swissquote Importer Guide

This guide explains how to prepare Swissquote Bank data for OpenSteuerAuszug.

## Required Input

The Swissquote importer reads the **German transaction-history CSV export** from
the Swissquote web interface. It does not parse PDF statements.

1. Log in at [trade.swissquote.ch](https://trade.swissquote.ch/).
2. Set the interface language to **Deutsch**.
3. Open **My Account → Transactions**.
4. Export a date range covering your **full holding history**, not just the tax
   year. Start before the first purchase of every security still held or sold in
   the tax year.
5. Download the CSV export.

The importer accepts tab- or semicolon-separated CSV files encoded as UTF-8 or
Windows-1252/cp1252.

Expected columns:

```text
Datum; Auftrag #; Transaktionen; Symbol; Name; ISIN; Anzahl; Stückpreis;
Kosten; Aufgelaufene Zinsen; Nettobetrag; Währung Nettobetrag;
Nettobetrag in der Währung des Kontos; Saldo; Währung
```

## Configuration

At minimum, set your personal details:

```toml
[general]
full_name = "Vorname Nachname"
canton = "ZH"
```

Optionally add the Swissquote account number used for the depot and cash
account labels:

```toml
[brokers.swissquote.accounts.main]
account_number = "1234567"
```

## Running

```console
opensteuerauszug process transactions_history.csv \
  --importer swissquote \
  --tax-year 2025 \
  --output Steuerauszug_2025.pdf \
  --xml-output Steuerauszug_2025.xml
```

`--tax-year` sets `--period-from` to January 1 and `--period-to` to December 31
of that year.

## Imported Data

The importer currently handles:

| Swissquote label | Imported as |
|---|---|
| Kauf / Verkauf | Security quantity mutation |
| Dividende | Security payment |
| Stockdividende | Security payment |
| Capital Gain | Security payment |
| Wertpapierleihe | Securities-lending payment, requires an ISIN |
| Verrechnungssteuer | Swiss withholding claim, only for CH ISINs |
| Quellensteuer | Foreign withholding evidence |
| Zinsen auf Einlagen | Bank-account interest |
| Zinsen auf Belastungen | Bank-account interest/charge |
| Rückzahlung | Security quantity reduction, requires a quantity |
| Depotgebühren | Expense type 22 |
| Spesen Steuerauszug | Expense type 10 |
| Forex-Belastung / Forex-Gutschrift | Cash movement, ignored for income |
| Auszahlung / Einzahlung / Twint / Zahlung | Cash movement, ignored for income |

`Währung Nettobetrag` is used for security trades and security payments.
`Nettobetrag in der Währung des Kontos`, `Saldo`, and `Währung` are used for
cash balances, cash interest, and expenses.

## Safety Rules

The importer fails fast instead of silently skipping potentially tax-relevant
rows.

- Unknown `Transaktionen` labels abort the import.
- Security rows without a valid ISIN abort the import.
- Internal transfers, reverse splits, mergers, rights issues, and similar
  position-changing corporate actions abort the import until explicit support is
  added.
- A reconstructed negative opening or closing quantity aborts the import. This
  usually means the CSV export does not contain the full history needed to
  compute the tax-year opening position.
- `Verrechnungssteuer` is only treated as Swiss withholding for CH ISINs.
  `Quellensteuer` and withholding on non-CH ISINs are treated as foreign
  withholding evidence for later Kursliste/payment reconciliation.

## Manual Review

After import, review the generated PDF/XML against your Swissquote statements:

- cash balances per currency,
- all securities and ISINs,
- opening and closing quantities,
- dividend and withholding dates/amounts,
- deductible expenses,
- warnings about securities missing from the Kursliste.

Crypto deposits are treated as cash movements. Crypto holdings are not imported
as securities by this importer.

## Troubleshooting

- **Unknown transaction type**: open an issue or PR with the exact German label
  and an anonymized example row.
- **Negative reconstructed position**: export the full transaction history back
  to the first purchase of that security.
- **Missing ISIN**: the row cannot be mapped safely. Add the item manually or
  provide an anonymized sample so support can be implemented.
- **Corporate action abort**: review the action manually. A split/merger/rights
  issue can change quantities and cannot be represented as a generic cash row.

Return to [User Guide](user_guide.md)
