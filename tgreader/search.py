"""Russian stemming, applied identically to indexed text and to queries.

SQLite's default `unicode61` tokenizer does NOT stem: searching "Захарова"
against a post containing "Захарову" returns zero hits (measured 2026-10-21).
Neither does `trigram`. Since Russian inflects heavily, a stemmer is what makes
search actually usable here.

This is a suffix-stripping stemmer, not Snowball. Three properties matter more
than linguistic precision, and the whole design serves them:

1. **DETERMINISTIC** -- the same word always yields the same stem, whether it is
   indexed or searched. An approximate but stable stemmer beats a precise but
   inconsistent one; inconsistency makes search silently return nothing.
2. **IDEMPOTENT** -- stem(stem(w)) == stem(w). Enforced by *iterating to a
   fixpoint* (see `stem_word`), not by hoping one pass is enough. One pass left
   "Захарову" -> "захаров" -> "захар", so a re-indexed post and a re-searched
   query landed on different tokens and became mutually unfindable.
3. **INFLECTION-COLLAPSING** -- case endings of one lemma must reach one token:
   "Захарова"/"Захарову", "санкция"/"санкций", "решение"/"решения".

The fixpoint iteration is also what makes suffix ORDER matter less: "санкция"
and "санкций" both strip down to "санкц" once repeated, regardless of whether
the `-ий` or the generic `-я` rule fires first. Ordering still matters for
which path you take, but no longer decides correctness on its own.
"""

from __future__ import annotations

import re

# Ordered longest-first within each grammatical class. Specific nominal
# endings (-ия/-ие/-ии) precede the generic single-vowel class so the common
# cases take the shortest sensible path instead of a long wrong one.
_SUFFIXES: tuple[str, ...] = (
    # --- verbs ---
    "ившись", "ывшись", "ующий", "яющий", "ающий", "емый", "ымый",
    "ивший", "ывший", "ешь", "ишь", "ете", "ите", "ать", "ять", "ить",
    "уть", "еть", "лся", "лась", "лось", "ются", "ится", "ается",
    "ла", "ло", "ли", "ет", "ют", "им", "ыл", "ал", "ял", "ул", "ть", "ся",
    # --- nominal: -ия/-ии/-ие must precede -ий and generic -и/-я/-е ---
    "иями", "ией", "ию", "ии", "ие", "ия", "ья", "ье",
    # --- participles / adjectives ---
    "ейший", "ейш", "ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые",
    "ых", "их", "ому", "ему", "ыми", "ими",
    # --- nouns ---
    "ами", "ями", "ах", "ях", "ов", "ев", "ью", "ей", "ям", "ем", "ом",
    "ам", "ум",
    # --- generic case endings, single vowels LAST ---
    "а", "я", "ы", "и", "о", "е", "у", "ю",
)

_MIN_STEM_LEN = 4
_MAX_PASSES = 6  # convergence bound; real words converge in 1-3
_WORD_RE = re.compile(r"[а-яёa-z]+", re.IGNORECASE)

# High-frequency words where stripping is wrong or destructive. A short safety
# net for terms common enough in this corpus to cause damage, not a lexicon.
_PROTECTED: frozenset[str] = frozenset(
    {
        "это", "как", "все", "всё", "всего", "его", "она", "они", "так",
        "уже", "еще", "или", "при", "для", "где", "когда", "что", "если",
        "быть", "новый", "ново", "свой", "своя", "наш", "ваш", "их", "им",
        "её", "нее", "нет", "да", "без", "над", "под", "про", "через",
        "между", "оно", "мы", "вы", "ты", "он", "за", "из", "по", "на",
        "со", "об", "до", "во", "не", "но", "же", "ли", "бы", "то", "вот",
        "раз", "два", "три", "год", "день", "рука", "лицо", "сам",
    }
)


def _strip_once(lowered: str) -> str:
    for suffix in _SUFFIXES:
        if not lowered.endswith(suffix):
            continue
        candidate = lowered[: -len(suffix)]
        # Length is the only guard. An earlier version also required the stem to
        # end in a vowel, which silently refused to strip "ова" from "захарова"
        # (-> "захаров", ends in 'в'), so no inflected pair collapsed and search
        # matched nothing at all.
        if len(candidate) >= _MIN_STEM_LEN:
            return candidate
    return lowered


# Suppletion: pairs where suffix stripping CANNOT reach the shared stem because
# the forms are not inflections of one another ("людей" is not a case ending of
# "человек"). These are the highest-frequency such words in a news corpus, so a
# dozen entries buys real search quality. Values are fixed points: they contain
# no listed suffix, so stemming them again is a no-op.
_SUPPLETION: dict[str, str] = {
    "человек": "человек", "человека": "человек", "человеку": "человек",
    "человеком": "человек",
    "люди": "человек", "людей": "человек", "людям": "человек", "людми": "человек",
    "год": "год", "года": "год", "году": "год", "годом": "год", "лет": "год",
    "ребенок": "ребенок", "ребенка": "ребенок", "ребенку": "ребенок",
    "детей": "ребенок",
    "раз": "раз", "раза": "раз", "разы": "раз",
    "день": "день", "дня": "день", "дней": "день",
}


def stem_word(word: str) -> str:
    """Strip endings to a fixpoint. Deterministic and idempotent by construction."""
    current = word.lower().replace("ё", "е")
    # Suppletion is checked BEFORE the length guard: "лет" is three characters,
    # so a length-first check returned it untouched and never reached the map.
    if current in _SUPPLETION:
        return _SUPPLETION[current]
    if len(current) <= _MIN_STEM_LEN or current in _PROTECTED:
        return current

    for _ in range(_MAX_PASSES):
        nxt = _strip_once(current)
        if nxt == current:
            break
        current = nxt
        if len(current) <= _MIN_STEM_LEN:
            break
    return current


def stem_text(text: str | None) -> str:
    """Normalize a whole document. This exact function is used on both sides."""
    if not text:
        return ""
    return " ".join(stem_word(word) for word in _WORD_RE.findall(text.lower()))


def stem_query(query: str | None) -> str:
    return stem_text(query)


def to_match_query(query: str) -> str:
    """Build an FTS5 MATCH expression from a user query.

    Stemmed tokens are quoted and ANDed, so a multi-word query means "contains
    all of these" -- the expected behaviour for a reader's search box. Quoting
    also makes FTS5 operators in user input inert instead of syntax errors.
    """
    tokens = stem_text(query).split()
    if not tokens:
        return ""
    return " AND ".join(f'"{token}"' for token in tokens)