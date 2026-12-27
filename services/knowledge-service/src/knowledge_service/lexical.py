"""IDF-weighted term matching fused with vector similarity during retrieval.

Catalog tables are mostly digits and product names, and every row of this
catalog looks alike to an embedding model: "UDSET BD H PRICE … ₹ 3100 ₹ 4200"
measures 0.55-0.57 cosine against a price question no matter which product it
belongs to. Measured against the live index, the one chunk that states
VICTORIA 9 = ₹3100 ranked 4th of 28 for "What is the price of the Victoria
size 9 planter?", so a top-3 vector search never returned it and the agent had
no price to read. The discriminating signal is the product name itself, which
only a lexical score can weigh - so retrieval scores term matches with
inverse-document frequency over the same tenant-scoped candidate set the
vector search already loads, and fuses the two signals.

No corpus is stored or trained: term statistics are computed per query over the
candidate chunks, which keeps this deterministic and tenant-isolated by
construction.
"""

from collections import Counter
from math import log
from re import finditer

# Okapi BM25 tuning. k1 above 1 rewards a term repeated inside a table row
# (a size header repeats the product name once per variant) without letting one
# long chunk dominate; b keeps the small length differences between chunks from
# mattering much.
_K1 = 1.5
_B = 0.75

# Filler words carry no product information but appear in every spoken query,
# so they are dropped before scoring. Product names and sizes are kept.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "can",
        "do",
        "does",
        "for",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "the",
        "to",
        "what",
        "when",
        "where",
        "which",
        "you",
        "your",
    }
)


def tokenize(text: str) -> list[str]:
    """Split text into lowercase scoring terms.

    Digits are kept whole (sizes and prices live in runs of digits) and any
    other token must be at least two characters and not filler.
    """
    terms: list[str] = []
    for match in finditer(r"[A-Za-z0-9]+", text.lower()):
        token = match.group()
        if token.isdigit():
            terms.append(token)
        elif len(token) > 1 and token not in _STOPWORDS:
            terms.append(token)
    return terms


def lexical_scores(query: str, documents: list[str]) -> list[float]:
    """Score each document for term overlap with ``query``, normalised 0..1.

    Scores use inverse document frequency across the supplied candidates, so a
    term that appears in one chunk of a 28-chunk catalog (a product name) is
    worth far more than one that appears in every table ("price"). The result is
    divided by the highest score in the batch, which keeps the lexical signal on
    the same 0..1 scale as cosine similarity for fusion. Documents that share no
    term with the query score 0.0; an empty query or an empty batch returns an
    all-zero list rather than an error.
    """
    if not documents:
        return []
    query_terms = set(tokenize(query))
    if not query_terms:
        return [0.0] * len(documents)

    term_counts = [Counter(tokenize(document)) for document in documents]
    lengths = [sum(count.values()) for count in term_counts]
    document_count = len(documents)
    average_length = sum(lengths) / document_count or 1.0
    document_frequency: Counter[str] = Counter()
    for count in term_counts:
        document_frequency.update(count.keys() & query_terms)

    scores: list[float] = []
    for index, count in enumerate(term_counts):
        length = lengths[index] or 1
        normaliser = _K1 * (1 - _B + _B * length / average_length)
        score = 0.0
        for term in query_terms:
            frequency = count.get(term, 0)
            if not frequency:
                continue
            inverse = log(
                1 + (document_count - document_frequency[term] + 0.5)
                / (document_frequency[term] + 0.5)
            )
            score += inverse * (frequency * (_K1 + 1)) / (frequency + normaliser)
        scores.append(score)

    highest = max(scores)
    if highest <= 0.0:
        return [0.0] * len(documents)
    return [score / highest for score in scores]
