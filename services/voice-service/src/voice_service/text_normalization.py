"""Text normalization for TTS synthesis.

Converts written text into speech-friendly format so ElevenLabs pronounces
prices, measurements, product codes, and abbreviations naturally.
"""

from __future__ import annotations

import re


def normalize_for_speech(text: str) -> str:
    """Normalize text for natural speech synthesis.

    Converts:
    - Currency: $29.99 → twenty-nine dollars and ninety-nine cents
    - Measurements: 12"x8" → twelve inches by eight inches
    - Product codes: SKU-1234 → S K U one two three four
    - Common abbreviations: ft → feet, in → inches, lb → pounds

    Preserves sentence structure and punctuation for TTS prosody.
    """
    if not text or not text.strip():
        return text

    result = text

    result = _normalize_currency(result)
    result = _normalize_measurements(result)
    result = _normalize_product_codes(result)
    result = _normalize_abbreviations(result)

    return result


def _normalize_currency(text: str) -> str:
    """Convert $29.99 to spoken form."""

    def _replace_currency(match: re.Match) -> str:
        dollars_str = match.group(1).replace(",", "")
        dollars = int(dollars_str)
        cents = int(match.group(2)) if match.group(2) else 0

        dollars_words = _number_to_words(dollars)
        if cents == 0:
            return f"{dollars_words} dollar{'s' if dollars != 1 else ''}"
        cents_words = _number_to_words(cents)
        return f"{dollars_words} dollars and {cents_words} cents"

    return re.sub(r"\$([\d,]+)(?:\.(\d{1,2}))?", _replace_currency, text)


def _normalize_measurements(text: str) -> str:
    """Convert 12"x8" or 12x8 inches to spoken form."""

    def _replace_dimension(match: re.Match) -> str:
        value1 = match.group(1)
        value2 = match.group(2)
        unit = match.group(3) if match.lastindex and match.lastindex >= 3 and match.group(3) else "inches"

        val1_words = _number_to_words(float(value1)) if "." in value1 else _number_to_words(int(value1))
        val2_words = _number_to_words(float(value2)) if "." in value2 else _number_to_words(int(value2))

        return f"{val1_words} {unit} by {val2_words} {unit}"

    text = re.sub(
        r'(\d+(?:\.\d+)?)["\']?\s*[xX]\s*(\d+(?:\.\d+)?)["\']?\s*(inches?|inch|in|feet|foot|ft|cm|mm|meters?|m)?',
        _replace_dimension,
        text,
        flags=re.IGNORECASE,
    )

    def _replace_single_measurement(match: re.Match) -> str:
        value = match.group(1)
        unit = match.group(2).lower()

        unit_map = {
            "in": "inches",
            "inch": "inches",
            "ft": "feet",
            "foot": "feet",
            "cm": "centimeters",
            "mm": "millimeters",
            "m": "meters",
        }
        spoken_unit = unit_map.get(unit, unit)

        val_words = _number_to_words(float(value)) if "." in value else _number_to_words(int(value))
        return f"{val_words} {spoken_unit}"

    text = re.sub(
        r"(\d+(?:\.\d+)?)\s*(inches?|inch|in|feet|foot|ft|cm|mm|meters?|m)\b",
        _replace_single_measurement,
        text,
        flags=re.IGNORECASE,
    )

    return text


def _normalize_product_codes(text: str) -> str:
    """Convert SKU-1234 to spoken form: S K U one two three four."""

    def _replace_sku(match: re.Match) -> str:
        prefix = match.group(1)
        number = match.group(2)

        prefix_spoken = " ".join(prefix.upper())
        number_spoken = " ".join(_digit_to_word(d) for d in number)

        return f"{prefix_spoken} {number_spoken}"

    return re.sub(r"\b([A-Za-z]+)-(\d+)\b", _replace_sku, text)


def _normalize_abbreviations(text: str) -> str:
    """Expand common abbreviations and convert numbers to words."""
    
    def _replace_number_abbrev(match: re.Match) -> str:
        value = match.group(1)
        unit = match.group(2).lower()
        
        unit_map = {
            "ft": "feet",
            "in": "inches",
            "lb": "pounds",
            "oz": "ounces",
            "gal": "gallons",
            "pt": "pints",
            "qt": "quarts",
        }
        spoken_unit = unit_map.get(unit, unit)
        val_words = _number_to_words(float(value)) if "." in value else _number_to_words(int(value))
        return f"{val_words} {spoken_unit}"
    
    text = re.sub(
        r"(\d+(?:\.\d+)?)\s*(ft|in|lb|oz|gal|pt|qt)\b",
        _replace_number_abbrev,
        text,
        flags=re.IGNORECASE,
    )
    
    return text


def _number_to_words(n: int | float) -> str:
    """Convert a number to spoken English words."""
    if isinstance(n, float):
        if n != int(n):
            integer_part = int(n)
            decimal_part = str(n).split(".")[1]
            integer_words = _number_to_words(integer_part)
            decimal_words = " ".join(_digit_to_word(d) for d in decimal_part)
            return f"{integer_words} point {decimal_words}"
        n = int(n)

    if n == 0:
        return "zero"

    ones = [
        "",
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
    ]
    tens = [
        "",
        "",
        "twenty",
        "thirty",
        "forty",
        "fifty",
        "sixty",
        "seventy",
        "eighty",
        "ninety",
    ]

    if n < 0:
        return "negative " + _number_to_words(-n)

    if n < 20:
        return ones[n]

    if n < 100:
        return tens[n // 10] + ("-" + ones[n % 10] if n % 10 else "")

    if n < 1000:
        return (
            ones[n // 100]
            + " hundred"
            + (" " + _number_to_words(n % 100) if n % 100 else "")
        )

    if n < 1000000:
        return (
            _number_to_words(n // 1000)
            + " thousand"
            + (" " + _number_to_words(n % 1000) if n % 1000 else "")
        )

    return str(n)


def _digit_to_word(d: str) -> str:
    """Convert a single digit to its spoken word."""
    digit_map = {
        "0": "zero",
        "1": "one",
        "2": "two",
        "3": "three",
        "4": "four",
        "5": "five",
        "6": "six",
        "7": "seven",
        "8": "eight",
        "9": "nine",
    }
    return digit_map.get(d, d)
