"""Tests for TTS text normalization."""

import pytest

from voice_service.text_normalization import normalize_for_speech


@pytest.mark.parametrize(
    "input_text,expected",
    [
        ("The price is $29.99.", "The price is twenty-nine dollars and ninety-nine cents."),
        ("It costs $5.", "It costs five dollars."),
        ("Total: $100.50", "Total: one hundred dollars and fifty cents"),
        ("That'll be $1,299.99", "That'll be one thousand two hundred ninety-nine dollars and ninety-nine cents"),
    ],
)
def test_normalize_currency(input_text: str, expected: str) -> None:
    """Currency amounts are converted to spoken form."""
    result = normalize_for_speech(input_text)
    assert result == expected


@pytest.mark.parametrize(
    "input_text,expected_substring",
    [
        ('The planter is 12"x8".', "twelve inches by eight inches"),
        ("It measures 10x10 inches.", "ten inches by ten inches"),
        ("Size: 6.5\" x 4.5\"", "six point five inches by four point five inches"),
    ],
)
def test_normalize_dimensions(input_text: str, expected_substring: str) -> None:
    """Dimensions are converted to spoken form."""
    result = normalize_for_speech(input_text)
    assert expected_substring in result


@pytest.mark.parametrize(
    "input_text,expected_substring",
    [
        ("SKU-1234 is available.", "S K U one two three four"),
        ("Product code ABC-567", "A B C five six seven"),
    ],
)
def test_normalize_product_codes(input_text: str, expected_substring: str) -> None:
    """Product codes are spelled out naturally."""
    result = normalize_for_speech(input_text)
    assert expected_substring in result


@pytest.mark.parametrize(
    "input_text,expected",
    [
        ("It's 10 ft long.", "It's ten feet long."),
        ("The width is 5 in.", "The width is five inches."),
        ("Weighs 20 lb.", "Weighs twenty pounds."),
    ],
)
def test_normalize_abbreviations(input_text: str, expected: str) -> None:
    """Common abbreviations are expanded."""
    result = normalize_for_speech(input_text)
    assert result == expected


def test_normalize_empty_string() -> None:
    """Empty strings pass through unchanged."""
    assert normalize_for_speech("") == ""
    assert normalize_for_speech("   ") == "   "


def test_normalize_no_changes_needed() -> None:
    """Text without special patterns passes through unchanged."""
    text = "This is a normal sentence about our products."
    assert normalize_for_speech(text) == text


def test_normalize_preserves_punctuation() -> None:
    """Sentence-ending punctuation is preserved for TTS prosody."""
    result = normalize_for_speech("The price is $29.99.")
    assert result.endswith(".")


def test_normalize_complex_sentence() -> None:
    """Multiple normalizations in one sentence work together."""
    input_text = "The SKU-1234 planter is 12\"x8\" and costs $29.99."
    result = normalize_for_speech(input_text)
    assert "S K U one two three four" in result
    assert "twelve inches by eight inches" in result
    assert "twenty-nine dollars and ninety-nine cents" in result
