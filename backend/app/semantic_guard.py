"""Deterministic guard for L2 (semantic) cache hits.

Embedding cosine alone cannot tell apart prompts that differ only in a
number, a named entity, or an opposite-intent verb ("enable" vs
"disable", "March 3" vs "March 30", "capital of France" vs "capital of
Germany"): those pairs are near-identical as vectors but need different
answers.  Before an L2 candidate is served, the incoming prompt and the
cached prompt are compared on three exact features; any mismatch blocks
the hit and the request falls through to the provider:

* numbers (digits and number words, normalized: "03" == "3", "3.0" == "3")
* capitalized entities (proper nouns / acronyms), compared only when
  both prompts carry at least one, so a paraphrase that drops a name
  ("capital of France" -> "the French capital") is not blocked here --
  cosine still has to clear the threshold for it
* opposite-intent antonym pairs and negation asymmetry

The guard is intentionally conservative: a false block costs one
provider call, a false hit serves a wrong answer.  It is shared by the
request path (``app.routes``) and the offline eval
(``evals/cache_eval.py``) so both measure the same decision.
"""

import re

_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]*")

_NUMBER_WORDS: dict[str, str] = {
    # "one" omitted: usually a pronoun, not a count
    "zero": "0", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16",
    "seventeen": "17", "eighteen": "18", "nineteen": "19",
    "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50",
    "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "hundred": "100", "thousand": "1000", "million": "1000000",
    "first": "1", "second": "2", "third": "3", "fourth": "4",
    "fifth": "5", "sixth": "6", "seventh": "7", "eighth": "8",
    "ninth": "9", "tenth": "10",
}

# Capitalized sentence openers / instruction verbs are not entities.
_NON_ENTITY_CAPITALS = frozenset(
    "what which who whom when where why how please explain describe list "
    "give tell show write summarize summarise translate book name define "
    "compare calculate convert generate create draft outline discuss "
    "the a an in on for to of and or if is are do does can could should "
    "i you we they he she it this that these those my your our their "
    "turn add remove enable disable increase decrease open close start "
    "stop allow block include exclude import export upload download "
    "monday tuesday wednesday thursday friday saturday sunday".split()
)
# Weekdays/months ARE entities for guard purposes (Monday != Tuesday);
# months are not in the stop set above, weekdays are handled separately.
_WEEKDAYS = frozenset(
    "monday tuesday wednesday thursday friday saturday sunday".split()
)
_MONTHS = frozenset(
    "january february march april may june july august september "
    "october november december".split()
)

_ANTONYM_PAIRS: tuple[tuple[str, str], ...] = (
    ("enable", "disable"), ("enabled", "disabled"),
    ("activate", "deactivate"), ("on", "off"),
    ("increase", "decrease"), ("raise", "lower"),
    ("higher", "lower"), ("more", "less"), ("maximum", "minimum"),
    ("add", "remove"), ("allow", "block"), ("allow", "deny"),
    ("open", "close"), ("start", "stop"), ("begin", "end"),
    ("create", "delete"), ("buy", "sell"), ("import", "export"),
    ("upload", "download"), ("include", "exclude"),
    ("login", "logout"), ("best", "worst"), ("before", "after"),
    ("always", "never"), ("with", "without"), ("approve", "reject"),
    ("accept", "decline"), ("forward", "backward"),
    ("upgrade", "downgrade"), ("connect", "disconnect"),
    ("show", "hide"), ("expand", "collapse"), ("lock", "unlock"),
    ("grant", "revoke"), ("install", "uninstall"),
    ("subscribe", "unsubscribe"), ("positive", "negative"),
    ("fastest", "slowest"), ("largest", "smallest"),
    ("biggest", "smallest"), ("oldest", "youngest"),
    ("longest", "shortest"), ("highest", "lowest"),
    ("earliest", "latest"), ("cheapest", "expensive"),
    ("increase", "reduce"), ("gain", "lose"), ("win", "lose"),
)

_NEGATIONS = frozenset(
    {"not", "no", "never", "cannot", "can't", "cant", "don't", "dont",
     "won't", "wont", "isn't", "aren't", "doesn't", "didn't", "without"}
)


def _normalize_number(raw: str) -> str:
    value = float(raw)
    return str(int(value)) if value == int(value) else str(value)


def extract_numbers(text: str) -> frozenset[str]:
    """All numeric values in *text*, digits and number words normalized."""
    numbers = {_normalize_number(m) for m in _NUMBER.findall(text)}
    for word in _WORD.findall(text.lower()):
        mapped = _NUMBER_WORDS.get(word)
        if mapped is not None:
            numbers.add(mapped)
    return frozenset(numbers)


def extract_entities(text: str) -> frozenset[str]:
    """Capitalized proper nouns / acronyms / month & weekday names."""
    entities: set[str] = set()
    if re.search(r"\bMay\s+\d", text):  # "May" the month, not the modal verb
        entities.add("may")
    for word in _WORD.findall(text):
        lower = word.lower()
        if lower == "may":
            continue
        if lower in _WEEKDAYS or lower in _MONTHS:
            entities.add(lower)
        elif word[0].isupper() and lower not in _NON_ENTITY_CAPITALS:
            entities.add(lower)
    return frozenset(entities)


def _words(text: str) -> frozenset[str]:
    return frozenset(w.lower() for w in _WORD.findall(text))


def _word_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in _WORD.findall(text.lower()):
        counts[word] = counts.get(word, 0) + 1
    return counts


def guard_mismatch_reason(incoming: str, cached: str) -> str | None:
    """Return why an L2 hit must be blocked, or None if it may be served."""
    in_numbers, cached_numbers = extract_numbers(incoming), extract_numbers(cached)
    if in_numbers != cached_numbers:
        return f"number mismatch {sorted(in_numbers)} != {sorted(cached_numbers)}"

    in_entities, cached_entities = extract_entities(incoming), extract_entities(cached)
    if in_entities and cached_entities and in_entities != cached_entities:
        return f"entity mismatch {sorted(in_entities)} != {sorted(cached_entities)}"

    in_words, cached_words = _words(incoming), _words(cached)
    in_counts, cached_counts = _word_counts(incoming), _word_counts(cached)
    for left, right in _ANTONYM_PAIRS:
        # Count-based flip: one pole gains occurrences while the other
        # loses them.  Counts (not presence) catch "turn on ... on
        # Android" vs "turn off ... on Android", where "on" appears in
        # both prompts but with different multiplicity.
        delta_left = in_counts.get(left, 0) - cached_counts.get(left, 0)
        delta_right = in_counts.get(right, 0) - cached_counts.get(right, 0)
        if (delta_left > 0 and delta_right < 0) or (
            delta_left < 0 and delta_right > 0
        ):
            return f"opposite intent {left} != {right}"

    in_neg = bool(in_words & _NEGATIONS)
    cached_neg = bool(cached_words & _NEGATIONS)
    if in_neg != cached_neg:
        return "negation mismatch"
    return None


def l2_guard_allows(incoming: str, cached: str) -> bool:
    return guard_mismatch_reason(incoming, cached) is None
