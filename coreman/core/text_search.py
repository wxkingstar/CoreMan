"""Tokens for the in-process searches (operation catalog, knowledge base).

Chinese text is split into character bigrams; English words are split at camel case and reduced
to the singular.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[A-Za-z]+|\d+")
_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def _stem(word: str) -> str:
    """Plural to singular, enough for `markets` to meet `market`."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for word in _WORD.findall(text):
        parts = [_stem(p.lower()) for p in _CAMEL.findall(word)] or [_stem(word.lower())]
        out.extend(parts)
        if len(parts) > 1:
            out.append(_stem(word.lower()))
    for run in _CJK.findall(text):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i : i + 2] for i in range(len(run) - 1))
    return out


def units(text: str) -> list[set[str]]:
    """The query's words and Chinese runs, each as the set of its search tokens."""
    out = [set(tokens(word)) for word in _WORD.findall(text)]
    out += [set(tokens(run)) for run in _CJK.findall(text)]
    return [unit for unit in out if unit]
