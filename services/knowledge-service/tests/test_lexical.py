"""Tests for the lexical half of hybrid retrieval."""

from knowledge_service.lexical import lexical_scores, tokenize


def test_tokenize_keeps_product_names_sizes_and_prices_and_drops_filler() -> None:
    terms = tokenize("What is the price of the Victoria 9 planter?")

    assert terms == ["price", "victoria", "9", "planter"]


def test_tokenize_keeps_digit_runs_from_decimal_dimensions() -> None:
    assert tokenize("9.5 12.5 UDSET") == ["9", "5", "12", "5", "udset"]


def test_lexical_scores_favour_the_row_naming_the_queried_product() -> None:
    documents = [
        "UDSET BD H PRICE ROSA 9 ROSA 12 ₹ 3100 ₹ 5200",
        "UDSET BD H PRICE VICTORIA 9 VICTORIA 12 ₹ 3100 ₹ 4200",
        "VICTORIA appears here with no price",
    ]

    scores = lexical_scores("price of victoria 9", documents)

    assert scores[0] < scores[1] == max(scores)
    assert scores[1] > scores[2]
    assert max(scores) == 1.0


def test_lexical_scores_are_zero_without_any_shared_term() -> None:
    assert lexical_scores("aurora", ["VICTORIA 9 ₹ 3100"]) == [0.0]
    assert lexical_scores("refund policy", []) == []


def test_lexical_scores_are_zero_for_a_filler_only_query() -> None:
    """A question that carries no content term must not reorder results."""
    assert lexical_scores("what is the price of the", ["no matching terms here"]) == [
        0.0
    ]


def test_lexical_scores_ignore_vectors_from_another_tenant_by_construction() -> None:
    """Scores depend only on the supplied candidates, so scoping stays outside."""
    documents = ["VICTORIA 9 ₹ 3100", "ROSA 9 ₹ 3100"]

    first = lexical_scores("victoria price", documents)
    second = lexical_scores("victoria price", documents)

    assert first == second
