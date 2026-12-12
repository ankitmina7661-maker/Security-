"""
abuse.py - abusive-language detection (Hinglish + English + Devanagari)
-----------------------------------------------------------------------
Pure Python, no Telegram imports, so it is easy to test.

How matching works
- Text is normalised: lowercase, unicode NFKC, zero-width chars removed,
  leetspeak undone (@->a, 0->o, 1->i, 3->e, $->s) and repeated letters
  collapsed ("randiiii" -> "randi").
- Short words (<= 4 letters, e.g. mc / bc / lund) must stand alone as a word,
  so "mc" does not fire inside "camcorder". Separators like "m,c" or "m.c"
  are still caught.
- Longer words only need a clean start ("randi" fires on "randiya" but not
  on "grandiose"), and letters may be split by a space or punctuation
  ("r a n d i", "ch.utiya").
- Non-Latin words (Devanagari) are matched as plain substrings.
"""

import re
import unicodedata
from functools import lru_cache

DEFAULT_WORDS = frozenset({
    # --- Hinglish ---
    "mc", "bc", "mkc", "bkl", "bsdk",
    "madarchod", "maderchod", "behenchod", "bhenchod", "behnchod",
    "bhosdike", "bhosdi", "bhosda",
    "chutiya", "chutiye", "chootiya", "chut",
    "gandu", "gaand",
    "randi", "randwa",
    "harami", "haramzada", "haramkhor",
    "lund", "lauda", "lavda", "lawda", "loda",
    "bhadwa", "bhadwe", "bhadve",
    "kamina", "kamine",
    # --- English ---
    "fuck", "fucker", "fucking", "fucked", "fuckin", "motherfucker",
    "bitch", "bastard", "asshole", "cunt", "slut", "whore",
    # --- Devanagari ---
    "मादरचोद", "बहनचोद", "भोसड़ीके", "चूतिया", "रंडी", "गांडू", "हरामी", "लौड़ा",
})

_LEET = str.maketrans({"@": "a", "0": "o", "1": "i", "3": "e", "$": "s"})
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)

_SEP_SHORT = r"[.,\-_*'\"|/\\+~`^:;]{0,2}"
_SEP_LONG = r"[\s.,\-_*'\"|/\\+~`^:;]{0,2}"


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).casefold()
    t = t.translate(_LEET)
    return re.sub(r"(.)\1+", r"\1", t)  # collapse repeated characters


@lru_cache(maxsize=512)
def _compile(words: frozenset) -> tuple:
    patterns = []
    for w in sorted(words):
        nw = normalize(w).strip()
        if not nw:
            continue
        if nw.isascii():
            short = len(nw) <= 4
            sep = _SEP_SHORT if short else _SEP_LONG
            body = sep.join(re.escape(ch) for ch in nw)
            end = r"(?![a-z0-9])" if short else ""
            patterns.append((w, re.compile(r"(?<![a-z0-9])" + body + end)))
        else:
            patterns.append((w, re.compile(re.escape(nw))))
    return tuple(patterns)


def find_abuse(text: str, words=DEFAULT_WORDS) -> list:
    """Returns the list of (original) words from `words` found in `text`."""
    if not text:
        return []
    norm = normalize(text)
    return [w for w, rx in _compile(frozenset(words)) if rx.search(norm)]


def censor(word: str) -> str:
    """'randi' -> 'r****' (so the notice itself doesn't repeat the abuse)."""
    return word[0] + "*" * (len(word) - 1) if len(word) > 1 else "*"


def clean_word(raw: str) -> str:
    """Normalises an admin-supplied word for storing in the list."""
    return raw.strip().casefold()
