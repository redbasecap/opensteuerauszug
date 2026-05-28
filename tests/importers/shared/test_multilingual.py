"""Tests for the shared multilingual classifier."""

import pytest

from opensteuerauszug.importers.shared.multilingual import (
    CORE_TRANSLATIONS,
    LocalizedClassifier,
    RowKind,
)


@pytest.fixture
def core_classifier() -> LocalizedClassifier:
    return LocalizedClassifier(
        exact=CORE_TRANSLATIONS["exact"],
        prefix=CORE_TRANSLATIONS["prefix"],
    )


def test_exact_match_per_language(core_classifier):
    """An exact phrase is recognised in each shipped language."""
    assert core_classifier.classify("Dividend", "en") == RowKind.DIVIDEND
    assert core_classifier.classify("Dividendo", "it") == RowKind.DIVIDEND
    assert core_classifier.classify("Dividende", "fr") == RowKind.DIVIDEND
    assert core_classifier.classify("Dividende", "de") == RowKind.DIVIDEND


def test_prefix_match_per_language(core_classifier):
    """A prefix phrase is recognised in each shipped language."""
    assert core_classifier.classify("Buy 60 iShares@20.08 EUR (IE00B3WJKG14)", "en") == RowKind.BUY
    assert (
        core_classifier.classify("Acquisto 80 iShares@8.306 EUR (IE00BYXPXL17)", "it")
        == RowKind.BUY
    )
    assert (
        core_classifier.classify("Achat 60 iShares@20.08 EUR (IE00B3WJKG14)", "fr") == RowKind.BUY
    )
    assert core_classifier.classify("Kauf 60 iShares@20.08 EUR (IE00B3WJKG14)", "de") == RowKind.BUY


def test_language_scoped_search_skips_other_languages(core_classifier):
    """When a language is given, hits in other languages are not used."""
    # "Dividendo" exists only in Italian; requesting English should miss.
    assert core_classifier.classify("Dividendo", "en") == RowKind.UNKNOWN
    assert core_classifier.classify("Dividendo", "it") == RowKind.DIVIDEND


def test_language_agnostic_search_picks_correct_kind(core_classifier):
    """Without a language hint, the first matching language wins."""
    assert core_classifier.classify("Impôt sur les dividendes") == RowKind.WITHHOLDING
    assert core_classifier.classify("Verkauf 10 Foo@1 EUR") == RowKind.SELL


def test_no_match_returns_unknown(core_classifier):
    """Phrases not in any vocabulary fall through to UNKNOWN."""
    assert core_classifier.classify("Something completely unknown") == RowKind.UNKNOWN
    assert core_classifier.classify("Something completely unknown", "en") == RowKind.UNKNOWN


def test_matching_is_case_insensitive(core_classifier):
    """Casing of input text does not affect classification."""
    assert core_classifier.classify("DIVIDEND", "en") == RowKind.DIVIDEND
    assert core_classifier.classify("dividend", "en") == RowKind.DIVIDEND
    assert core_classifier.classify("buy 10 Foo@1 EUR", "en") == RowKind.BUY
