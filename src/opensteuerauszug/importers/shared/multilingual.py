"""Multilingual row-description classifier shared across broker importers.

Broker CSV/JSON exports describe transaction rows in the user's account
language.  Each importer used to maintain its own hardcoded EN/DE/FR/IT
vocabulary; this module centralises the shared core so additional brokers
get the same multilingual coverage by default and only need to ship a
small overrides dict for broker-specific terms.

The classifier is intentionally simple: a flat mapping from row kind to
per-language exact and prefix vocabularies, with case-insensitive
matching on the input text.  Higher-level brokers that need richer
behaviour (e.g. sign-split FX rows, contains-matching) can run their own
patterns alongside this classifier and fall back to it for the portable
terms.
"""

from __future__ import annotations

import enum
from typing import Mapping, Optional


class RowKind(enum.Enum):
    """Portable, broker-agnostic transaction row kinds."""

    DIVIDEND = "dividend"
    INTEREST = "interest"
    BUY = "buy"
    SELL = "sell"
    FEE = "fee"
    WITHHOLDING = "withholding"
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    FX = "fx"
    CORPORATE_ACTION = "corporate_action"
    TRANSFER_IN = "transfer_in"
    TRANSFER_OUT = "transfer_out"
    UNKNOWN = "unknown"


# Language-keyed translation map: kind -> language code -> list of phrases.
LangMap = Mapping[RowKind, Mapping[str, list[str]]]


class LocalizedClassifier:
    """Classify a row description into a :class:`RowKind` across languages.

    Parameters
    ----------
    exact:
        Phrases that must match the entire description (case-insensitive).
    prefix:
        Phrases that must be a case-insensitive prefix of the description.
    """

    def __init__(self, exact: LangMap, prefix: LangMap) -> None:
        # Pre-lowercase phrases once so classify() is cheap.
        self._exact: dict[str, dict[str, RowKind]] = {}
        for kind, by_lang in exact.items():
            for lang, phrases in by_lang.items():
                bucket = self._exact.setdefault(lang.lower(), {})
                for phrase in phrases:
                    bucket[phrase.lower()] = kind

        self._prefix: dict[str, list[tuple[str, RowKind]]] = {}
        for kind, by_lang in prefix.items():
            for lang, phrases in by_lang.items():
                bucket = self._prefix.setdefault(lang.lower(), [])
                for phrase in phrases:
                    bucket.append((phrase.lower(), kind))

    def classify(self, text: str, language: Optional[str] = None) -> RowKind:
        """Return the :class:`RowKind` matching *text*, or ``UNKNOWN``.

        If *language* is given, only that language's phrases are searched.
        Otherwise every registered language is searched and the first hit
        wins, with exact matches preferred over prefix matches.
        """
        lowered = text.lower()
        langs: list[str]
        if language is not None:
            langs = [language.lower()]
        else:
            langs = list({*self._exact.keys(), *self._prefix.keys()})

        for lang in langs:
            kind = self._exact.get(lang, {}).get(lowered)
            if kind is not None:
                return kind

        for lang in langs:
            for phrase, kind in self._prefix.get(lang, ()):
                if lowered.startswith(phrase):
                    return kind

        return RowKind.UNKNOWN


# Portable EN/DE/FR/IT vocabulary shared by multiple brokers.  Broker
# importers are free to extend these via per-broker override dicts (see
# the Schwab importer for an example).  Phrases below are the canonical
# spellings used by at least one broker we already import; matching is
# case-insensitive, so the casing here is purely for readability.
CORE_TRANSLATIONS: dict[str, LangMap] = {
    "exact": {
        RowKind.DIVIDEND: {
            "en": ["Dividend"],
            "it": ["Dividendo"],
            "fr": ["Dividende"],
            "de": ["Dividende"],
        },
        RowKind.WITHHOLDING: {
            "en": ["Dividend Tax", "Withholding Tax"],
            "it": ["Imposta sui dividendi"],
            "fr": ["Impôt sur les dividendes"],
            "de": ["Dividendensteuer"],
        },
        RowKind.DEPOSIT: {
            "en": ["Deposit"],
            "it": ["Deposito"],
            "fr": ["Dépôt"],
            "de": ["Einzahlung"],
        },
    },
    "prefix": {
        RowKind.BUY: {
            "en": ["Buy "],
            "it": ["Acquisto "],
            "fr": ["Achat "],
            "de": ["Kauf "],
        },
        RowKind.SELL: {
            "en": ["Sell "],
            "it": ["Vendita "],
            "fr": ["Vente "],
            "de": ["Verkauf "],
        },
        RowKind.TRANSFER_IN: {
            "en": ["Transfer from"],
            "de": ["Überweisung von"],
        },
        RowKind.TRANSFER_OUT: {
            "en": ["Transfer to"],
            "de": ["Überweisung an"],
        },
        RowKind.CORPORATE_ACTION: {
            "en": ["Corporate Action Cash Settlement"],
        },
    },
}
